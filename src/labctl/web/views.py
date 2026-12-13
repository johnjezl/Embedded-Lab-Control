"""
Web views for lab controller dashboard.
"""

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
    power_cycle_with_bindings,
    power_off_board,
    power_on_with_bindings,
)
from labctl.core.models import AddressType, PlugType, PortType, Status
from labctl.power import PowerController, PowerState
from labctl.web import claims
from labctl.web.api import (
    begin_power_cycle,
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
    # #84 §7: the board's last release statement, when it said "not
    # functional" (the one a claim must acknowledge where required).
    try:
        nonfunctional = g.manager.last_nonfunctional_release(sbc.name)
    except Exception:  # noqa: BLE001 - the page still shows the rest
        current_app.logger.warning(
            "Last release of '%s' unavailable", sbc.name, exc_info=True
        )
        nonfunctional = None

    return render_template(
        "sbc_detail.html",
        sbc=sbc,
        power_state=power_state,
        power_labels=_power_labels() if sbc.power_plug else {},
        power_refresh_seconds=POWER_REFRESH_SECONDS,
        active_claim=active_claim,
        nonfunctional=nonfunctional,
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
            success = power_on_with_bindings(g.manager, sbc, controller)
            msg = "Power ON" if success else "Failed to power on"
        elif action == "off":
            success = power_off_board(g.manager, sbc, controller)
            msg = "Power OFF" if success else "Failed to power off"
        else:
            success = power_cycle_with_bindings(g.manager, sbc, controller)
            msg = "Power cycled" if success else "Failed to power cycle"

        flash(msg, "success" if success else "error")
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
