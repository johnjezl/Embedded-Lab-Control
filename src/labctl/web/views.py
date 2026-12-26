"""
Web views for lab controller dashboard.
"""

from dataclasses import replace

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    stream_with_context,
    url_for,
)

from labctl.actuators.runtime import (
    ClaimLostDuringWait,
    power_cycle_with_bindings,
    power_off_board,
    power_on_with_bindings,
)
from labctl.core import custody as custody_rules
from labctl.core import timeutil
from labctl.core.models import AddressType, PlugType, PortType, Status
from labctl.power import PowerController, PowerState
from labctl.web import claims
from labctl.web.api import (
    begin_power_cycle,
    claim_still_free,
    end_power_cycle,
    outlet_cycle_in_progress,
)

views_bp = Blueprint("views", __name__)

#: How often the dashboard refreshes its watts (the baseline interval).
POWER_REFRESH_SECONDS = 5


def power_label(entry: dict, poller_running: bool) -> dict:
    """What the dashboard shows for a board's watts: ``text`` and a
    ``title`` (tooltip), from its :func:`latest_power` entry. Built here
    once, for the first render and for the refreshes alike."""
    state = entry.get("state")
    if entry.get("watts") is not None:
        title = f"At the wall, {entry['age_seconds']:g} s ago"
        if entry.get("watched"):
            title += "; watched (about 3 readings a second)"
        return {
            "text": f"{entry['watts']:.2f} W",
            "title": title,
            "watched": bool(entry.get("watched")),
        }
    if state == "not_metering":
        return {"text": "", "title": "This plug outlet can't meter power"}
    if not poller_running:
        return {
            "text": "– W",
            "title": "No power poller running (the monitor daemon samples power)",
        }
    if entry.get("measured_at"):
        title = f"No reading for {entry['age_seconds']:g} s"
    else:
        title = "No reading in the last 10 minutes"
    if state and state != "sampling":
        title += f" (poller: {state})"
    return {"text": "– W", "title": title}


def _power_labels(*, quiet: bool = True) -> dict[str, dict]:
    """Each plugged board's watts label, from the stored readings only (the
    page never reads a plug for them). A failure gives {} when ``quiet``
    (the page still renders, without watts), else it is raised."""
    from labctl.power.samples import latest_power

    try:
        now = latest_power(
            g.manager,
            sample_interval_seconds=g.config.power_sampling.sample_interval_seconds,
        )
    except Exception:
        current_app.logger.exception("reading the latest power samples")
        if not quiet:
            raise
        return {}
    running = now["poller"]["running"]
    return {name: power_label(e, running) for name, e in now["boards"].items()}


def _for_this_lab(status):
    """A board's custody badges as this lab shows them: no acknowledgement
    badge ("Ack needed to claim", "Ack required") when claims are disabled
    (nothing can be claimed)."""
    if status is not None and status.ack_required and not g.config.claims.enabled:
        return replace(status, ack_required=False, ack_pending=False)
    return status


def _custody_status(sbc_name=None) -> dict:
    """Each board's custody badges (ResourceManager.custody_status); {} if
    the lookup fails: the page still renders, without them."""
    try:
        found = g.manager.custody_status(sbc_name)
    except Exception:  # noqa: BLE001 - the page still shows the rest
        current_app.logger.exception("reading the boards' custody status")
        return {}
    return {name: _for_this_lab(status) for name, status in found.items()}


#: How many holders, declared changes per holder and actors per period
#: the custody timeline shows before a "show more" (#87). Holders: as many
#: as a compact custody block lists.
CUSTODY_SHOWN_HOLDERS = custody_rules.CUSTODY_COMPACT_MAX_HOLDERS
CUSTODY_SHOWN_CHANGES = 3
CUSTODY_SHOWN_ACTORS = 3
#: The most holders the page renders (shown and in "show more"), and the
#: most actors per period: the rest is a line pointing at the CLI and REST,
#: which have it all. A board's declared changes per holder are already
#: capped (CHANGES_MAX_PER_CLAIM); periods follow the holders rendered.
CUSTODY_MAX_HOLDERS = 50
CUSTODY_MAX_ACTORS = 50


def observed_parts(observed) -> list:
    """A released holder's ``observed`` state (what labctl recorded at the
    release, ResourceManager.observed_state) as short parts for one line:
    power state, SD card position, image flashed, relay states. [] when
    nothing was recorded."""
    if not isinstance(observed, dict):
        return []
    parts = []
    # As observed_state records them: power null is "nothing on record"
    # (unknown), like an SDWire's null position; sdwire null is "no
    # SDWire" (left out). A part missing from the dict is left out.
    if "power" in observed:
        power = observed["power"]
        state = power.get("state") if isinstance(power, dict) else None
        parts.append(f"power {state or 'unknown'}")
    sdwire = observed.get("sdwire")
    if isinstance(sdwire, dict):
        parts.append(f"SD card on {sdwire.get('position') or 'unknown'}")
    image = observed.get("image_flashed")
    if isinstance(image, dict) and image.get("image"):
        parts.append(f"image {image['image']}")
    relays = [
        f"{r.get('purpose')}={r.get('state') or 'unknown'}"
        for r in observed.get("relays") or []
        if isinstance(r, dict)
    ]
    if relays:
        parts.append("relays " + ", ".join(relays))
    return parts


def _flagged_holder(holders: list, nonfunctional) -> "int | None":
    """The index of the holder whose release is ``nonfunctional`` (the
    board's last release statement, when it said not functional), or
    None when it isn't in the timeline.

    That release is the board's newest claim ended ``released``
    (:meth:`ResourceManager.last_nonfunctional_release`). Holders are the
    board's claims newest first, and the listed ones are its newest, so it
    is the first holder that ended ``released`` when it is listed at all:
    no claim newer than a listed holder is left out. Matched by place, not
    by time: a holder's ``ended_at`` is min(released_at, expires_at), so a
    release recorded just past the deadline ends at the deadline.
    """
    if nonfunctional is None:
        return None
    for i, holder in enumerate(holders):
        if holder.get("ended") == "released":
            statement = holder.get("statement") or {}
            return i if statement.get("functional") == "no" else None
    return None


def _period_view(period: dict) -> dict:
    """A period of ``actions_by_period`` as the page lays it out: the
    first actors shown, then up to CUSTODY_MAX_ACTORS in a "show more",
    and how many more are left out."""
    actions = period.get("actions") or []
    return {
        "period": period,
        "shown": actions[:CUSTODY_SHOWN_ACTORS],
        "more": actions[CUSTODY_SHOWN_ACTORS:CUSTODY_MAX_ACTORS],
        "omitted": max(0, len(actions) - CUSTODY_MAX_ACTORS),
    }


def _unstated_holder(holders: list) -> "int | None":
    """The index of the board's most recent ended claim, when it is in
    the timeline and ended without a statement (the "No statement"
    badge's holder)."""
    for i, holder in enumerate(holders):
        if holder.get("ended") != "active":
            return i if holder.get("statement") is None else None
    return None


def custody_timeline(block: dict, nonfunctional=None, no_statement=False) -> dict:
    """The custody timeline's layout, from a full custody block with no
    caller identity (ResourceManager.get_custody(..., board_history=True)).
    It only arranges the block: every holder, change and count shown is
    the block's.

    The items, newest first: each holder (``kind`` "holder", with its
    observed state as parts and the period of actions by others while it
    held the board, if any) and each period of actions outside any claim
    (``kind`` "gap"), placed where ``actions_by_period`` puts it: the
    period after the newest holder (``to`` null) first, then each holder
    followed by the gap before it (whose ``to`` is the holder's
    ``acquired_at``). At most CUSTODY_MAX_HOLDERS holders (and their
    periods) are laid out; ``omitted_holders`` and ``omitted_periods``
    count the rest.

    ``shown`` and ``earlier`` are the items split before the holder past
    CUSTODY_SHOWN_HOLDERS (``earlier_holders``: how many holders are in
    ``earlier``). ``flagged``: the index of the not-functional release's
    holder (``flagged_rendered``: it is laid out). ``unstated``: with
    ``no_statement`` (the badge), the index of the last ended holder,
    which ended without a statement (``unstated_rendered``: it is laid
    out). ``fingerprint_from``: the rendered holder ``last_fingerprint``
    comes from (custody_block's last release: the newest claim with a
    statement, which is the newest holder with one when any holder has
    one), else None. ``released``: a holder
    in the window released the board with a statement. ``holders``: how
    many holders are laid out (none: the actions alone, no table).
    ``empty``: nothing
    on record.
    """
    holders = block.get("holders_since") or []
    periods = block.get("actions_by_period") or []
    by_window = {}
    for i, holder in enumerate(holders):
        by_window.setdefault((holder.get("acquired_at"), holder.get("ended_at")), i)
    by_start = {}
    for i, holder in enumerate(holders):
        by_start.setdefault(holder.get("acquired_at"), i)
    during: dict[int, dict] = {}
    gap_before: dict[int, dict] = {}
    top, unplaced = [], []
    for period in periods:
        if period.get("during"):
            i = by_window.get((period.get("from"), period.get("to")))
            if i is not None and i not in during:
                during[i] = period
                continue
        elif period.get("to") is None:
            top.append(period)
            continue
        else:
            i = by_start.get(period.get("to"))
            if i is not None and i not in gap_before:
                gap_before[i] = period
                continue
        unplaced.append(period)  # not expected: shown last rather than lost
    flagged = _flagged_holder(holders, nonfunctional)
    unstated = _unstated_holder(holders) if no_statement else None
    # The holder last_fingerprint comes from: custody_block's last release
    # is the newest claim with a statement, which is the newest holder with
    # one whenever any holder has one (every claim newer than a holder in
    # the window is a holder).
    fingerprint_index = next(
        (
            i
            for i, h in enumerate(holders[:CUSTODY_MAX_HOLDERS])
            if h.get("statement") is not None
        ),
        None,
    )

    def gap(period: dict) -> dict:
        return {"kind": "gap", **_period_view(period)}

    items = [gap(p) for p in top]
    rendered_periods = len(top)
    split = None
    laid_out = holders[:CUSTODY_MAX_HOLDERS]
    for i, holder in enumerate(laid_out):
        if i == CUSTODY_SHOWN_HOLDERS:
            split = len(items)
        period = during.get(i)
        items.append(
            {
                "kind": "holder",
                "index": i,
                "holder": holder,
                "observed": (
                    observed_parts(holder.get("observed"))
                    if "observed" in holder
                    else None
                ),
                "during": _period_view(period) if period else None,
                "flagged": i == flagged,
                "unstated": i == unstated,
                "fingerprint": i == fingerprint_index,
            }
        )
        rendered_periods += period is not None
        if i in gap_before:
            items.append(gap(gap_before[i]))
            rendered_periods += 1
    if len(laid_out) == len(holders):
        items.extend(gap(p) for p in unplaced)
        rendered_periods += len(unplaced)
    before = block.get("actions_before_listed")
    if before and laid_out:
        # The core listed only the newest holders: the actions before the
        # oldest of them, as one period.
        items.append(
            {
                "kind": "gap",
                "before_listed": True,
                **_period_view(
                    {
                        "from": block.get("baseline"),
                        "to": laid_out[-1].get("acquired_at"),
                        "during": False,
                        "actions": before,
                    }
                ),
            }
        )
    if split is None:
        split = len(items)
    return {
        "shown": items[:split],
        "earlier": items[split:],
        "earlier_holders": max(0, len(laid_out) - CUSTODY_SHOWN_HOLDERS),
        "omitted_holders": len(holders)
        - len(laid_out)
        + (block.get("holders_omitted") or 0),
        "omitted_periods": len(periods) - rendered_periods,
        "flagged": flagged,
        "flagged_rendered": flagged is not None and flagged < CUSTODY_MAX_HOLDERS,
        "unstated": unstated,
        "unstated_rendered": unstated is not None and unstated < CUSTODY_MAX_HOLDERS,
        "holders": len(laid_out),
        "fingerprint_index": fingerprint_index,
        "fingerprint_from": (
            holders[fingerprint_index] if fingerprint_index is not None else None
        ),
        "released": any(h.get("ended") == "released" for h in holders),
        "empty": not (
            holders or periods or block.get("last_fingerprint") or block.get("warning")
        ),
    }


def _custody_section(sbc) -> dict:
    """The detail page's custody card (#87): the board's history over the
    window labctl keeps, nobody's custody (get_custody with
    ``board_history``, no since), its badge, and the last release's
    "not functional" statement.

    All three are read in one database snapshot (db.snapshot nests: the
    manager's own snapshots join it), so a release recorded meanwhile is
    in all of them or none, and at one ``now``, so a claim running out
    meanwhile is too. The badge's text is the block's ``warning``;
    its kind (and the acknowledgement state) is custody_status's, from the
    same snapshot and the same warning_text. Each part that fails is
    logged and left out; the page still renders.
    """
    retention_days = g.config.claims.auto_prune_released_after_days
    found = {
        "error": False,
        "block": None,
        "nonfunctional": None,
        "badge": None,
        "claims_enabled": g.config.claims.enabled,
    }
    status = None
    # One time for every read: a claim reaching its deadline while the page
    # renders is ended in the block and in the badge, or in neither.
    now = timeutil.now()
    try:
        with g.manager.db.snapshot():
            try:
                found["block"] = g.manager.get_custody(
                    sbc.name,
                    None,
                    since=None,
                    full=True,
                    retention_days=retention_days,
                    board_history=True,
                    max_holders=CUSTODY_MAX_HOLDERS,
                    now=now,
                )
            except Exception:  # noqa: BLE001 - the page still shows the rest
                current_app.logger.exception("Custody of '%s' unavailable", sbc.name)
            try:
                found["nonfunctional"] = g.manager.last_nonfunctional_release(sbc.name)
            except Exception:  # noqa: BLE001 - the page still shows the rest
                current_app.logger.warning(
                    "Last release of '%s' unavailable", sbc.name, exc_info=True
                )
            try:
                status = g.manager.custody_status(sbc.name, now=now).get(sbc.name)
            except Exception:  # noqa: BLE001 - the page still shows the rest
                current_app.logger.exception(
                    "Custody status of '%s' unavailable", sbc.name
                )
    except Exception:  # noqa: BLE001 - the snapshot itself failed
        current_app.logger.exception("Custody of '%s' unavailable", sbc.name)
    block = found["block"]
    if status is not None:
        warning = block.get("warning") if block is not None else status.warning
        found["badge"] = _for_this_lab(replace(status, warning=warning))
    if block is None:
        found["error"] = True
        return found
    horizon = custody_rules.custody_horizon(now, retention_days)
    found["horizon"] = timeutil.iso(horizon)
    # A board added after the window start has its whole history here.
    added = timeutil.from_db(getattr(sbc, "created_at", None))
    found["added_at"] = timeutil.iso(added) if added and added > horizon else None
    found["timeline"] = custody_timeline(
        block,
        found["nonfunctional"],
        found["badge"] is not None and found["badge"].no_statement,
    )
    return found


@views_bp.route("/power/latest.json")
def power_latest():
    """The dashboard's watts refresh (session-authenticated, unlike
    ``/api/power/latest``, which wants an API key when auth is on). A
    failure is a 500, so the page marks its watts stale rather than
    clearing them."""
    try:
        return {"boards": _power_labels(quiet=False)}
    except Exception as e:  # noqa: BLE001 - logged in _power_labels
        return {"error": str(e)}, 500


@views_bp.route("/")
def index():
    """Dashboard home page."""
    sbcs = g.manager.list_sbcs()

    # Get power states for SBCs with plugs
    power_states = {}
    for sbc in sbcs:
        if sbc.power_plug:
            try:
                controller = PowerController.from_plug(sbc.power_plug)
                power_states[sbc.name] = controller.get_state()
            except Exception:
                power_states[sbc.name] = PowerState.UNKNOWN

    # Index active claims by SBC name for dashboard badges
    claims_by_sbc = {c.sbc_name: c for c in g.manager.list_active_claims()}

    return render_template(
        "dashboard.html",
        sbcs=sbcs,
        power_states=power_states,
        power_labels=_power_labels(),
        power_refresh_seconds=POWER_REFRESH_SECONDS,
        claims_by_sbc=claims_by_sbc,
        custody_status=_custody_status(),
        PowerState=PowerState,
    )


@views_bp.route("/sbc/<name>")
def sbc_detail(name: str):
    """SBC detail page."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    power_state = None
    if sbc.power_plug:
        try:
            controller = PowerController.from_plug(sbc.power_plug)
            power_state = controller.get_state()
        except Exception:
            power_state = PowerState.UNKNOWN

    # Load active claim for this SBC
    active_claim = g.manager.get_active_claim(sbc.name)
    # #84 §7, #87: the custody card, its badge and the last release's "not
    # functional" statement (the one a claim must acknowledge where
    # required), from one snapshot.
    custody = _custody_section(sbc)

    return render_template(
        "sbc_detail.html",
        sbc=sbc,
        custody_status=custody["badge"],
        custody=custody,
        shown_changes=CUSTODY_SHOWN_CHANGES,
        custody_recorded_only=custody_rules.CUSTODY_RECORDED_ONLY,
        power_state=power_state,
        power_labels=_power_labels() if sbc.power_plug else {},
        power_refresh_seconds=POWER_REFRESH_SECONDS,
        active_claim=active_claim,
        nonfunctional=custody["nonfunctional"],
        PowerState=PowerState,
        Status=Status,
        PortType=PortType,
        AddressType=AddressType,
        PlugType=PlugType,
    )


@views_bp.route("/sbc/<name>/power/<action>", methods=["POST"])
def sbc_power_action(name: str, action: str):
    """Handle power control actions."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    if not sbc.power_plug:
        flash("No power plug assigned", "error")
        return redirect(url_for("views.sbc_detail", name=name))

    if action not in ("on", "off", "cycle"):
        flash(f"Unknown action: {action}", "error")
        return redirect(url_for("views.sbc_detail", name=name))

    refusal = claims.check(name)
    if refusal:
        return claims.refusal_page(refusal, name)

    # Same guards as REST: one cycle of an outlet at a time, rate-limited,
    # and no on/off of an outlet while it is being cycled.
    if action == "cycle":
        busy = begin_power_cycle(sbc)
        if busy:
            flash(f"Error: {busy}", "error")
            return redirect(url_for("views.sbc_detail", name=name))
    elif outlet_cycle_in_progress(sbc):
        flash(
            f"Error: a power cycle of {name!r}'s power outlet is in progress; "
            "retry when it has finished",
            "error",
        )
        return redirect(url_for("views.sbc_detail", name=name))

    success = False
    try:
        controller = PowerController.from_plug(sbc.power_plug)

        if action == "on":
            success = power_on_with_bindings(
                g.manager, sbc, controller, after_wait=claim_still_free(name)
            )
            msg = "Power ON" if success else "Failed to power on"
        elif action == "off":
            success = power_off_board(g.manager, sbc, controller)
            msg = "Power OFF" if success else "Failed to power off"
        else:
            # A claim lost while the board is off leaves it off, and the
            # error below says so (#143).
            with claims.keepalive(name) as keepalive:
                success = power_cycle_with_bindings(
                    g.manager, sbc, controller, claim_check=keepalive.checkpoint
                )
            msg = "Power cycled" if success else "Failed to power cycle"

        flash(msg, "success" if success else "error")
    except ClaimLostDuringWait as e:
        # Claimed by someone else while the power-on waited (#143).
        return claims.refusal_page(e.refusal, name)
    except Exception as e:
        flash(f"Error: {e}", "error")
    finally:
        if action == "cycle":
            end_power_cycle(sbc, success)

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/console")
def sbc_console(name: str):
    """SBC console page with xterm.js terminal."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    # Find console port
    port = sbc.console_port

    return render_template(
        "console.html",
        sbc=sbc,
        port=port,
    )


@views_bp.route("/sbc/<name>/history")
def sbc_history(name: str):
    """SBC status history page."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    # Get status history
    history = g.manager.get_status_history(sbc_id=sbc.id, limit=100)

    return render_template(
        "status_history.html",
        sbc=sbc,
        history=history,
        Status=Status,
    )


#: The edit form's marker that it carries the custody_ack_required
#: checkbox: an unchecked checkbox sends nothing, so without the marker
#: "unchecked" and "not in this form" would look the same.
CUSTODY_ACK_FIELD = "custody_ack_required"
CUSTODY_ACK_MARKER = "custody_ack_required_present"


def _custody_ack_from_form(form, sbc) -> "bool | None":
    """The edit form's custody_ack_required (#84 §7): None (leave it)
    when the form has no checkbox (no marker: an older page, another
    client) or when it matches the stored value (so a save that changes
    other fields doesn't audit it); else whether the box was checked."""
    if CUSTODY_ACK_MARKER not in form:
        return None
    wanted = CUSTODY_ACK_FIELD in form
    return None if wanted == sbc.custody_ack_required else wanted


@views_bp.route("/sbc/<name>/edit", methods=["POST"])
def sbc_edit(name: str):
    """Handle SBC edit form."""
    from flask import request

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    new_name = request.form.get("name", "").strip() or None
    project = request.form.get("project", "").strip() or None
    description = request.form.get("description", "").strip() or None
    ssh_user = request.form.get("ssh_user", "").strip() or "root"
    status = request.form.get("status", "").strip()
    custody_ack_required = _custody_ack_from_form(request.form, sbc)

    status_enum = Status(status) if status else None

    refusal = claims.check(name, shared=False)
    if refusal:
        return claims.refusal_page(refusal, name)

    # Only pass new_name if it actually changed
    rename = new_name if new_name and new_name != name else None

    g.manager.update_sbc(
        sbc.id,
        name=rename,
        project=project,
        description=description,
        ssh_user=ssh_user,
        status=status_enum,
        custody_ack_required=custody_ack_required,
    )

    display_name = rename or name
    flash(f"Updated SBC '{display_name}'", "success")
    return redirect(url_for("views.sbc_detail", name=display_name))


@views_bp.route("/sbc/<name>/port/assign", methods=["POST"])
def sbc_port_assign(name: str):
    """Handle port assignment form."""
    from flask import request

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    port_type = request.form.get("port_type", "").strip()
    alias = request.form.get("alias", "").strip() or None
    device = request.form.get("device", "").strip()
    tcp_port = request.form.get("tcp_port", "").strip()
    baud_rate = request.form.get("baud_rate", "115200").strip()

    if not port_type or not device:
        flash("Port type and device are required", "error")
        return redirect(url_for("views.sbc_detail", name=name))

    # The boards already wired to this console are checked too: otherwise
    # a claimed board's console could be typed into through this one.
    refusal = claims.check(
        name,
        shared=False,
        sharers=dict(
            serial_device_path=device,
            tcp_port=claims.port_number(tcp_port),
        ),
    )
    if refusal:
        return claims.refusal_page(refusal, name)

    try:
        g.manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType(port_type),
            device_path=device,
            tcp_port=int(tcp_port) if tcp_port else None,
            baud_rate=int(baud_rate),
            alias=alias,
        )
        flash(f"Assigned {port_type} port", "success")
    except Exception as e:
        flash(f"Error: {e}", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/port/remove/<port_type>", methods=["POST"])
def sbc_port_remove(name: str, port_type: str):
    """Remove port assignment."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    refusal = claims.check(name, shared=False)
    if refusal:
        return claims.refusal_page(refusal, name)

    if g.manager.remove_serial_port(sbc.id, PortType(port_type)):
        flash(f"Removed {port_type} port", "success")
    else:
        flash(f"No {port_type} port to remove", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/network/set", methods=["POST"])
def sbc_network_set(name: str):
    """Handle network address form."""
    from flask import request

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    address_type = request.form.get("address_type", "").strip()
    ip_address = request.form.get("ip_address", "").strip()
    mac_address = request.form.get("mac_address", "").strip() or None
    hostname = request.form.get("hostname", "").strip() or None

    if not address_type or not ip_address:
        flash("Address type and IP are required", "error")
        return redirect(url_for("views.sbc_detail", name=name))

    refusal = claims.check(name, shared=False)
    if refusal:
        return claims.refusal_page(refusal, name)

    try:
        g.manager.set_network_address(
            sbc_id=sbc.id,
            address_type=AddressType(address_type),
            ip_address=ip_address,
            mac_address=mac_address,
            hostname=hostname,
        )
        flash(f"Set {address_type} address", "success")
    except Exception as e:
        flash(f"Error: {e}", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/network/remove/<address_type>", methods=["POST"])
def sbc_network_remove(name: str, address_type: str):
    """Remove network address."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    refusal = claims.check(name, shared=False)
    if refusal:
        return claims.refusal_page(refusal, name)

    if g.manager.remove_network_address(sbc.id, AddressType(address_type)):
        flash(f"Removed {address_type} address", "success")
    else:
        flash(f"No {address_type} address to remove", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/plug/assign", methods=["POST"])
def sbc_plug_assign(name: str):
    """Handle power plug assignment form."""
    from flask import request

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    plug_type = request.form.get("plug_type", "").strip()
    address = request.form.get("address", "").strip()
    plug_index = request.form.get("plug_index", "1").strip()

    if not plug_type or not address:
        flash("Plug type and address are required", "error")
        return redirect(url_for("views.sbc_detail", name=name))

    # Outlets are numbered from 1; index 0 addresses every outlet on a
    # Tasmota device at once.
    if claims.port_number(plug_index) is None:
        flash("Plug index must be a whole number from 1 to 65535", "error")
        return redirect(url_for("views.sbc_detail", name=name))
    try:
        plug_type_enum = PlugType(plug_type)
    except ValueError:
        flash(f"Unknown plug type: {plug_type}", "error")
        return redirect(url_for("views.sbc_detail", name=name))

    # The boards already on this outlet are checked too: otherwise a
    # claimed board could be powered through this one.
    refusal = claims.check(
        name,
        shared=False,
        sharers=dict(plug=(plug_type_enum.value, address, int(plug_index))),
    )
    if refusal:
        return claims.refusal_page(refusal, name)

    try:
        g.manager.assign_power_plug(
            sbc_id=sbc.id,
            plug_type=plug_type_enum,
            address=address,
            plug_index=int(plug_index),
        )
        flash(f"Assigned {plug_type} plug", "success")
    except Exception as e:
        flash(f"Error: {e}", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/plug/remove", methods=["POST"])
def sbc_plug_remove(name: str):
    """Remove power plug assignment."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    refusal = claims.check(name, shared=False)
    if refusal:
        return claims.refusal_page(refusal, name)

    if g.manager.remove_power_plug(sbc.id):
        flash("Removed power plug", "success")
    else:
        flash("No power plug to remove", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/sbc/<name>/claim/force-release", methods=["POST"])
def sbc_force_release(name: str):
    """Force-release a claim from the web dashboard."""
    from flask import request as flask_request

    from labctl.core.models import ClaimNotFoundError

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        flash(f"SBC '{name}' not found", "error")
        return redirect(url_for("views.index"))

    if not claims.web_actor().operator:
        g.manager.record_override_refusal(
            name, f"{flask_request.method} {flask_request.path}"
        )
        flash(
            "Only operators may force-release a claim; your user has role 'agent'.",
            "error",
        )
        return redirect(url_for("views.sbc_detail", name=name))

    reason = flask_request.form.get("reason", "force-released via web dashboard")
    try:
        g.manager.force_release_claim(name, reason, released_by=claims.web_user_name())
        flash(f"Force-released claim on '{name}'", "success")
    except ClaimNotFoundError:
        flash(f"No active claim on '{name}'", "error")

    return redirect(url_for("views.sbc_detail", name=name))


@views_bp.route("/settings")
def settings():
    """Settings page."""
    from flask import current_app

    config = current_app.config.get("LABCTL_CONFIG")

    return render_template(
        "settings.html",
        config=config,
    )


@views_bp.route("/activity")
def activity():
    """Live activity-stream page."""
    broadcaster = current_app.config.get("ACTIVITY_BROADCASTER")
    initial = broadcaster.recent() if broadcaster else []
    return render_template(
        "activity.html",
        initial_events=[e.to_dict() for e in initial],
    )


@views_bp.route("/activity/stream")
def activity_stream():
    """Server-Sent Events feed of live activity events.

    Sends a one-shot hydration of the last N events, then live events
    as they arrive. Keeps alive with a comment-only frame every 15s.
    """
    from labctl.web.activity_broadcaster import iter_sse_frames

    broadcaster = current_app.config.get("ACTIVITY_BROADCASTER")
    if broadcaster is None:
        return Response("Activity broadcaster not initialized", status=503)

    response = Response(
        stream_with_context(iter_sse_frames(broadcaster)),
        mimetype="text/event-stream",
    )
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"  # disable nginx buffering
    return response
