"""
REST API endpoints for lab controller.
"""

import logging
import threading
import time
from urllib.parse import parse_qs

from flask import Blueprint, Response, current_app, g, jsonify, request
from flask.typing import ResponseReturnValue

from labctl import __version__
from labctl.actuators.runtime import (
    ActuationError,
    ClaimLostDuringWait,
    OutletWait,
    PowerLeftOffError,
    PrePowerCheckError,
    board_cycle_delay,
    power_cycle_with_bindings,
    power_off_board,
    power_on_with_bindings,
)
from labctl.core import audit
from labctl.core.manager import outlets_overlap, plug_outlet_key
from labctl.core.models import PortType, Status
from labctl.power import PowerController, PowerOutcomeUnknownError, PowerState
from labctl.web import claims

api_bp = Blueprint("api", __name__)
logger = logging.getLogger(__name__)

# Rate limiting and overlap: keyed by plug outlet (type, address, index),
# not board name, since a cycle switches every board on the outlet. A
# cycle blocks its request for the whole delay, so the in-progress marker
# (not the time of the last cycle) is what refuses an overlapping one.
_power_cycle_times: dict[tuple, float] = {}
POWER_CYCLE_MIN_INTERVAL = 5.0  # seconds
_power_cycles_in_progress: set[tuple] = set()
_power_cycle_lock = threading.Lock()


def _outlet_key(sbc) -> tuple:
    return plug_outlet_key(sbc.power_plug)


def outlet_cycle_in_progress(sbc) -> bool:
    """Whether a REST/web power cycle of ``sbc``'s outlet is running in
    this server (``on``/``off`` are refused meanwhile)."""
    key = _outlet_key(sbc)
    with _power_cycle_lock:
        return any(outlets_overlap(key, k) for k in _power_cycles_in_progress)


def begin_power_cycle(sbc) -> str | None:
    """Mark a REST/web power cycle of ``sbc``'s outlet as started, before
    anything is switched; return why it must not start instead (a cycle
    of that outlet is running, or the last one ended under
    POWER_CYCLE_MIN_INTERVAL ago). Pair with :func:`end_power_cycle`."""
    key = _outlet_key(sbc)
    now = time.monotonic()
    with _power_cycle_lock:
        if any(outlets_overlap(key, k) for k in _power_cycles_in_progress):
            return (
                f"a power cycle of {sbc.name!r}'s power outlet is already in "
                "progress"
            )
        last = max(
            (t for k, t in _power_cycle_times.items() if outlets_overlap(key, k)),
            default=float("-inf"),
        )
        elapsed = now - last
        if elapsed < POWER_CYCLE_MIN_INTERVAL:
            wait = POWER_CYCLE_MIN_INTERVAL - elapsed
            return f"Rate limited: wait {wait:.1f}s before next power cycle"
        _power_cycles_in_progress.add(key)
    return None


def end_power_cycle(sbc, success: bool) -> None:
    """The cycle begun with :func:`begin_power_cycle` is over; a
    successful one starts the rate-limit interval."""
    key = _outlet_key(sbc)
    with _power_cycle_lock:
        _power_cycles_in_progress.discard(key)
        if success:
            _power_cycle_times[key] = time.monotonic()


def claim_still_free(sbc_name: str):
    """An ``after_wait`` for power_on_with_bindings: after a power-on's wait
    (#141), refuse as the claim check before it would if the board was
    claimed meanwhile (#143)."""

    def check():
        refusal = claims.check(sbc_name)
        if refusal:
            raise ClaimLostDuringWait(sbc_name, refusal)

    return check


def sbc_to_dict(sbc) -> dict:
    """Convert SBC model to JSON-serializable dict."""
    return sbc.to_dict(include_ids=True)


def _refused(refusal):
    """JSON response for a claim refusal (see labctl.web.claims.check)."""
    body, status = refusal
    return jsonify(body), status


# --- SBC Endpoints ---


@api_bp.route("/sbcs", methods=["GET"])
def list_sbcs():
    """List all SBCs."""
    project = request.args.get("project")
    status = request.args.get("status")

    status_filter = Status(status) if status else None
    sbcs = g.manager.list_sbcs(project=project, status=status_filter)

    return jsonify(
        {
            "sbcs": [sbc_to_dict(sbc) for sbc in sbcs],
            "count": len(sbcs),
        }
    )


@api_bp.route("/sbcs/<name>", methods=["GET"])
def get_sbc(name: str):
    """Get SBC details."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    return jsonify(sbc_to_dict(sbc))


@api_bp.route("/sbcs", methods=["POST"])
def create_sbc():
    """Create new SBC."""
    data = request.get_json()
    if not data or "name" not in data:
        return jsonify({"error": "name is required"}), 400

    try:
        sbc = g.manager.create_sbc(
            name=data["name"],
            project=data.get("project"),
            description=data.get("description"),
            ssh_user=data.get("ssh_user", "root"),
        )
        return jsonify(sbc_to_dict(sbc)), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/sbcs/<name>", methods=["PUT"])
def update_sbc(name: str):
    """Update SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    data = request.get_json() or {}

    status = None
    if "status" in data:
        try:
            status = Status(data["status"])
        except ValueError:
            return jsonify({"error": f"Invalid status: {data['status']}"}), 400

    # #84 §7: a JSON boolean only (a string or a number is refused, not
    # read as on); null or absent leaves it.
    custody_ack_required = data.get("custody_ack_required")
    if custody_ack_required is not None and not isinstance(custody_ack_required, bool):
        return (
            jsonify(
                {
                    "error": "invalid_custody_ack_required",
                    "field": "custody_ack_required",
                    "message": (
                        "custody_ack_required must be a JSON boolean (true or "
                        "false). Nothing was changed."
                    ),
                }
            ),
            400,
        )

    refusal = claims.check(sbc.name, shared=False)
    if refusal:
        return _refused(refusal)

    updated = g.manager.update_sbc(
        sbc.id,
        name=data.get("name"),
        project=data.get("project"),
        description=data.get("description"),
        ssh_user=data.get("ssh_user"),
        status=status,
        custody_ack_required=custody_ack_required,
    )

    return jsonify(sbc_to_dict(updated))


@api_bp.route("/sbcs/<name>", methods=["DELETE"])
def delete_sbc(name: str):
    """Delete SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    from labctl.core.models import ClaimConflict, UnknownSBCError

    # Force only past the claim there before the check: the caller's own
    # (it goes with the board; nobody else can claim it meanwhile) or, for
    # an operator's override, the one check() logs (also with claims
    # disabled, when nothing is checked). A claim made after it isn't
    # forced: delete_sbc refuses it below.
    actor = claims.web_actor()
    try:
        current = g.manager.get_active_claim(sbc.name)
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{name}' not found"}), 404
    force = current is not None and (
        actor.holds(current) or (claims.override_requested() and actor.operator)
    )

    refusal = claims.check(sbc.name, shared=False)
    if refusal:
        return _refused(refusal)
    try:
        deleted = g.manager.delete_sbc(sbc.id, force=force)
    except ClaimConflict as exc:
        # Claimed meanwhile, or claims are disabled (nothing is checked,
        # but a claimed board is only deleted with override_claim).
        return jsonify(claims.claimed_error(sbc.name, exc.claim)), 409
    if deleted:
        return jsonify({"message": f"SBC '{name}' deleted"}), 200
    return jsonify({"error": "Failed to delete SBC"}), 500


# --- Power Endpoints ---


@api_bp.route("/sbcs/<name>/power", methods=["GET"])
def get_power_status(name: str):
    """Get power status for SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    if not sbc.power_plug:
        return jsonify({"error": "No power plug assigned"}), 400

    try:
        controller = PowerController.from_plug(sbc.power_plug)
        state = controller.get_state()
        return jsonify(
            {
                "name": name,
                "state": state.value,
                "plug_type": sbc.power_plug.plug_type.value,
                "plug_address": sbc.power_plug.address,
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@api_bp.route("/sbcs/<name>/power/reading", methods=["GET"])
def get_power_reading(name: str):
    """Read the power an SBC draws now, at its plug outlet (#94).

    The same fields as the MCP power_read tool. Errors carry a ``code``
    (labctl.power.metering.error_code): sbc_not_found (404),
    no_power_plug (400), not_metering
    (409: the plug can't report power), missing_extra (500), read_failed
    (502: the plug didn't answer), internal_error (500).
    """
    from labctl.power.metering import read_sbc_power

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return _power_error(name, "sbc_not_found", f"SBC '{name}' not found", 404)
    try:
        return jsonify(read_sbc_power(g.manager, sbc))
    except Exception as e:  # always JSON, as the other power routes are
        return _power_exception(name, e)


def _power_error(name: str, code: str, message: str, status: int):
    """A power route's error, in the REST API's convention: ``error`` is
    the message, and ``code`` the code MCP and the CLI give as ``error``."""
    return jsonify({"error": message, "code": code, "sbc_name": name}), status


def _power_exception(name: str, exc: Exception):
    """A power route's error for an exception, by its code
    (labctl.power.metering.error_code); labctl's own faults
    (internal_error) are logged with their traceback."""
    from labctl.power.metering import error_code

    code, status = error_code(exc)
    if code == "internal_error":
        current_app.logger.exception("power route %s failed", request.path)
    return _power_error(name, code, str(exc), status)


@api_bp.route("/sbcs/<name>/power/samples", methods=["GET"])
def get_power_samples(name: str):
    """An SBC's power over a window, from the stored readings (#94).

    Query: ``since`` (required), ``until`` (default now): labctl's clock,
    ISO-8601, UTC without an offset; ``include_samples`` (true/1),
    ``max_samples`` (1-2000, default 200). The same fields as MCP
    power_samples. Read-only: never claim-gated, records no activity.
    Errors carry a ``code``: sbc_not_found (404), no_power_plug and
    invalid_window (400), not_metering (409), no_poller (503),
    internal_error (500).
    """
    from labctl.power.samples import sbc_window

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return _power_error(name, "sbc_not_found", f"SBC '{name}' not found", 404)
    include = request.args.get("include_samples", "").lower() in ("1", "true", "yes")
    try:
        max_samples = int(request.args.get("max_samples", 200))
    except ValueError:
        return _power_error(
            name, "invalid_window", "max_samples must be a whole number", 400
        )
    if not 1 <= max_samples <= 2000:
        return _power_error(
            name, "invalid_window", "max_samples must be from 1 to 2000", 400
        )
    try:
        return jsonify(
            sbc_window(
                g.manager,
                sbc,
                request.args.get("since"),
                request.args.get("until"),
                sample_interval_seconds=(
                    g.config.power_sampling.sample_interval_seconds
                ),
                include_samples=include,
                max_samples=max_samples,
            )
        )
    except Exception as e:  # always JSON, by its code
        return _power_exception(name, e)


@api_bp.route("/sbcs/<name>/power/watch", methods=["POST"])
def watch_power(name: str):
    """Sample an SBC's power at the watch rate (about 3 Hz) for a while
    (#94). Body: ``{"minutes": N}`` (default 10, at most
    power_sampling.max_watch_minutes; 0 stops the caller's own watches;
    with auth off every REST caller is api:anonymous, so it stops theirs
    too).
    The same fields as MCP power_watch. Recorded in the activity stream;
    not claim-gated (it changes nothing on the board). Errors carry a
    ``code``: sbc_not_found (404), no_power_plug and invalid_window (400),
    internal_error (500).
    """
    from labctl.power.samples import sbc_watch

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return _power_error(name, "sbc_not_found", f"SBC '{name}' not found", 404)
    minutes = _json_body().get("minutes", 10)
    sampling = g.config.power_sampling
    try:
        return jsonify(
            sbc_watch(
                g.manager,
                sbc,
                minutes,
                max_minutes=sampling.max_watch_minutes,
                watch_hz=sampling.watch_hz,
            )
        )
    except Exception as e:  # always JSON, by its code
        return _power_exception(name, e)


@api_bp.route("/power/latest", methods=["GET"])
def get_power_latest():
    """Every plugged board's latest stored reading (#94 part 3): what the
    dashboard's watts show. Reads only the database, never a plug."""
    from labctl.power.samples import latest_power

    try:
        return jsonify(
            latest_power(
                g.manager,
                sample_interval_seconds=(
                    g.config.power_sampling.sample_interval_seconds
                ),
            )
        )
    except Exception as e:  # always JSON, as the other power routes are
        current_app.logger.exception("reading the latest power samples")
        return jsonify({"error": str(e), "code": "internal_error"}), 500


@api_bp.route("/sbcs/<name>/power", methods=["POST"])
def control_power(name: str):
    """Control power for SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    if not sbc.power_plug:
        return jsonify({"error": "No power plug assigned"}), 400

    data = _json_body()
    action = data.get("action")
    if not isinstance(action, str):
        return jsonify({"error": "action is required (on, off, cycle)"}), 400

    action = action.lower()
    if action not in ["on", "off", "cycle"]:
        return jsonify({"error": "action must be on, off, or cycle"}), 400

    # Skipping the rest of the cycle delay on "on" (#141, D027): a reason
    # is required, as over MCP, so automation says why.
    no_wait = data.get("no_wait", False)
    reason = data.get("reason")
    if not isinstance(no_wait, bool):
        return jsonify({"error": "no_wait must be true or false"}), 400
    if reason is not None and not isinstance(reason, str):
        return jsonify({"error": "reason must be a string"}), 400
    reason = (reason or "").strip() or None
    if action != "on" and (no_wait or reason):
        return jsonify({"error": "no_wait and reason go with action on"}), 400
    if no_wait and not reason:
        return (
            jsonify(
                {
                    "error": (
                        "no_wait needs a reason: say why the board can't wait "
                        "out its cycle delay"
                    )
                }
            ),
            400,
        )
    if reason and not no_wait:
        return jsonify({"error": "reason goes with no_wait"}), 400

    delay = None
    if action == "cycle":
        # Omitted: the outlet's minimum (runtime.board_cycle_delay: the
        # largest of the boards' stored delays, 3 s for one with none),
        # which is also the minimum of a given delay. An out-of-range
        # value, or an out-of-range stored one, is refused before anything
        # is switched.
        if "delay" in data and data["delay"] is None:
            return (
                jsonify({"error": "delay must be a number of seconds, not null"}),
                400,
            )
        try:
            delay = board_cycle_delay(g.manager, sbc, data.get("delay"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    refusal = claims.check(sbc.name)
    if refusal:
        return _refused(refusal)

    # Rate limit power cycles to prevent hardware damage. Marked before
    # the cycle starts: it blocks for the whole delay, and an overlapping
    # request must not start a second one.
    if action == "cycle":
        busy = begin_power_cycle(sbc)
        if busy:
            return jsonify({"error": busy}), 429
    elif outlet_cycle_in_progress(sbc):
        # Switching the outlet mid-cycle would undo or race the cycle.
        return (
            jsonify(
                {
                    "error": (
                        f"a power cycle of {sbc.name!r}'s power outlet is in "
                        "progress; retry when it has finished"
                    ),
                    "switched": False,
                }
            ),
            409,
        )

    success = False
    wait = OutletWait()
    try:
        controller = PowerController.from_plug(sbc.power_plug)

        if action == "on":
            success = power_on_with_bindings(
                g.manager,
                sbc,
                controller,
                no_wait=no_wait,
                reason=reason,
                wait=wait,
                after_wait=claim_still_free(sbc.name),
            )
        elif action == "off":
            success = power_off_board(g.manager, sbc, controller)
        else:
            with claims.keepalive(sbc.name) as keepalive:
                success = power_cycle_with_bindings(
                    g.manager,
                    sbc,
                    controller,
                    delay,
                    claim_check=keepalive.checkpoint,
                )

        if success:
            try:
                state = controller.get_state()
            except Exception as e:  # noqa: BLE001 - the switch itself worked
                logger.warning("%s: state after power %s: %s", name, action, e)
                state = PowerState.UNKNOWN
            body = {
                "name": name,
                "action": action,
                "success": True,
                "state": state.value,
            }
            if action == "cycle":
                body["delay_seconds"] = delay.seconds
                body["delay_source"] = delay.source
            elif action == "on":
                # The wait for the outlet's cycle delay (#141): 0 when the
                # outlet had been off long enough (or wasn't switched off).
                body["wait_seconds"] = round(wait.waited, 3)
                if wait.delay is not None:
                    body["delay_seconds"] = wait.delay.seconds
                    body["delay_source"] = wait.delay.source
                if no_wait:
                    body["wait_skipped_seconds"] = round(wait.skipped or 0.0, 3)
            return jsonify(body)
        else:
            return (
                jsonify(
                    {
                        "name": name,
                        "action": action,
                        "success": False,
                        "error": "Power operation failed",
                    }
                ),
                500,
            )
    except ClaimLostDuringWait as e:
        # Claimed by someone else while the power-on waited (#143).
        return _refused(e.refusal)
    except PowerLeftOffError as e:
        # The caller lost the board while the cycle had it off (#143, D033).
        # Not 409, which promises that nothing was switched.
        body = {
            "error": "left_off",
            "sbc_name": e.board,
            "boards_left_off": e.boards,
            "switched": True,
            "state": e.state,
            "reason": e.reason,
            "message": str(e),
        }
        return jsonify(body), 423
    except ActuationError as e:
        # Refused before anything was switched (the pre-check, or a strap
        # that failed before power-on): the board is as it was. A strap
        # failure after a cycle's power-off is a 500.
        if isinstance(e, PrePowerCheckError) or action == "on":
            return jsonify({"error": str(e), "switched": False}), 409
        return jsonify({"error": str(e)}), 500
    except PowerOutcomeUnknownError as e:
        # The command was sent: not a plain failure (#104).
        body = {"error": str(e), "outcome": "unknown", "state": e.state.value}
        return jsonify(body), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if action == "cycle":
            end_power_cycle(sbc, success)


# --- Port Endpoints ---


@api_bp.route("/sbcs/<name>/ports", methods=["POST"])
def assign_port(name: str):
    """Assign serial port to SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    data = request.get_json()
    if not data or "type" not in data or "device" not in data:
        return jsonify({"error": "type and device are required"}), 400
    if not isinstance(data["device"], str) or not data["device"].strip():
        return jsonify({"error": "device must be a device path"}), 400

    try:
        port_type = PortType(data["type"])
    except ValueError:
        return jsonify({"error": f"Invalid port type: {data['type']}"}), 400

    # Resolve serial device name to ID
    serial_device_id = None
    sd_name = data.get("serial_device")
    if sd_name:
        sd = g.manager.get_serial_device_by_name(sd_name)
        if sd:
            serial_device_id = sd.id

    # The boards already wired to this console are checked too: otherwise
    # a claimed board's console could be typed into through this one.
    refusal = claims.check(
        sbc.name,
        shared=False,
        sharers=dict(
            serial_device_path=data["device"],
            serial_device_id=serial_device_id,
            # Anything else is left to assign_serial_port to refuse.
            tcp_port=claims.port_number(data.get("tcp_port")),
        ),
    )
    if refusal:
        return _refused(refusal)

    try:
        port = g.manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=port_type,
            device_path=data["device"],
            tcp_port=data.get("tcp_port"),
            baud_rate=data.get("baud_rate", 115200),
            alias=data.get("alias"),
            serial_device_id=serial_device_id,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return (
        jsonify(
            {
                "id": port.id,
                "type": port.port_type.value,
                "device": port.device_path,
                "tcp_port": port.tcp_port,
                "baud_rate": port.baud_rate,
                "alias": port.alias,
            }
        ),
        201,
    )


@api_bp.route("/sbcs/<name>/console/info", methods=["GET"])
def get_console_info(name: str):
    """Get console connection info for an SBC.

    Returns the information needed to connect to the SBC's serial console,
    including TCP port, baud rate, and proxy port if available.
    """
    from flask import current_app

    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    console_port = sbc.console_port
    if not console_port:
        return jsonify({"error": "No console port assigned"}), 400

    config = current_app.config.get("LABCTL_CONFIG")

    response = {
        "name": name,
        "device_path": console_port.device_path,
        "baud_rate": console_port.baud_rate,
        "tcp_port": console_port.tcp_port,
        "tcp_host": "localhost",
    }

    # Add proxy info if available
    if config and config.proxy:
        response["proxy"] = {
            "port_base": config.proxy.port_base,
            "write_policy": config.proxy.write_policy,
            "max_clients": config.proxy.max_clients,
        }

    # Add connection commands
    if console_port.tcp_port:
        response["connect_commands"] = {
            "netcat": f"nc localhost {console_port.tcp_port}",
            "telnet": f"telnet localhost {console_port.tcp_port}",
        }
    else:
        baud = console_port.baud_rate
        dev = console_port.device_path
        response["connect_commands"] = {
            "picocom": f"picocom -b {baud} {dev}",
        }

    return jsonify(response)


@api_bp.route("/ports", methods=["GET"])
def list_ports():
    """List all serial port assignments."""
    ports = g.manager.list_serial_ports()

    # Get SBC names
    sbc_names = {}
    for sbc in g.manager.list_sbcs():
        sbc_names[sbc.id] = sbc.name

    return jsonify(
        {
            "ports": [
                {
                    "id": p.id,
                    "sbc_id": p.sbc_id,
                    "sbc_name": sbc_names.get(p.sbc_id),
                    "type": p.port_type.value,
                    "device": p.device_path,
                    "tcp_port": p.tcp_port,
                    "baud_rate": p.baud_rate,
                }
                for p in ports
            ],
            "count": len(ports),
        }
    )


# --- Status Endpoints ---


@api_bp.route("/health", methods=["GET"])
def health_check():
    """System health check."""
    return jsonify(
        {
            "status": "healthy",
            "version": __version__,
        }
    )


@api_bp.route("/status", methods=["GET"])
def get_status():
    """Get status overview of all SBCs."""
    sbcs = g.manager.list_sbcs()

    status_list = []
    for sbc in sbcs:
        status_data = {
            "name": sbc.name,
            "project": sbc.project,
            "status": sbc.status.value,
            "ip": sbc.primary_ip,
            "power": None,
        }

        # Get power state if plug assigned
        if sbc.power_plug:
            try:
                controller = PowerController.from_plug(sbc.power_plug)
                state = controller.get_state()
                status_data["power"] = state.value
            except Exception:
                status_data["power"] = "error"

        status_list.append(status_data)

    return jsonify(
        {
            "sbcs": status_list,
            "count": len(status_list),
        }
    )


@api_bp.route("/sbcs/<name>/history", methods=["GET"])
def get_sbc_history(name: str):
    """Get status history for an SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    limit = request.args.get("limit", 100, type=int)
    history = g.manager.get_status_history(sbc_id=sbc.id, limit=limit)

    return jsonify(
        {
            "sbc_name": name,
            "history": history,
            "count": len(history),
        }
    )


@api_bp.route("/sbcs/<name>/uptime", methods=["GET"])
def get_sbc_uptime(name: str):
    """Get uptime statistics for an SBC."""
    sbc = g.manager.get_sbc_by_name(name)
    if not sbc:
        return jsonify({"error": f"SBC '{name}' not found"}), 404

    uptime = g.manager.get_uptime(sbc.id)
    if uptime is None:
        return jsonify({"error": "No uptime data available"}), 404

    return jsonify(uptime)


@api_bp.route("/health/check", methods=["GET", "POST"])
def run_health_check():
    """Run health checks on SBCs.

    GET: Returns cached/last check results
    POST: Runs a new health check and returns results
    """
    from flask import current_app

    from labctl.health import CheckType, HealthChecker

    # Get config from app
    config = current_app.config.get("LABCTL_CONFIG")

    # Create checker
    checker = HealthChecker(
        ping_timeout=config.health.ping_timeout if config else 2.0,
        serial_timeout=config.health.serial_timeout if config else 2.0,
    )

    # Get optional SBC filter
    sbc_name = request.args.get("sbc")

    # Get check types
    check_type = request.args.get("type", "all")
    if check_type == "all":
        types = [CheckType.PING, CheckType.SERIAL, CheckType.POWER]
    else:
        try:
            types = [CheckType(check_type)]
        except ValueError:
            return jsonify({"error": f"Invalid check type: {check_type}"}), 400

    # Get SBCs to check
    if sbc_name:
        sbc = g.manager.get_sbc_by_name(sbc_name)
        if not sbc:
            return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
        sbcs = [sbc]
    else:
        sbcs = g.manager.list_sbcs()

    # Run checks
    results = checker.check_all(sbcs, types)

    # Format results for JSON
    output = {}
    for name, summary in results.items():
        sbc_result = {
            "recommended_status": (
                summary.recommended_status.value if summary.recommended_status else None
            ),
        }

        if summary.ping_result:
            sbc_result["ping"] = {
                "success": summary.ping_result.success,
                "message": summary.ping_result.message,
                "duration_ms": summary.ping_result.duration_ms,
            }

        if summary.serial_result:
            sbc_result["serial"] = {
                "success": summary.serial_result.success,
                "message": summary.serial_result.message,
                "duration_ms": summary.serial_result.duration_ms,
            }

        if summary.power_result:
            sbc_result["power"] = {
                "success": summary.power_result.success,
                "message": summary.power_result.message,
                "duration_ms": summary.power_result.duration_ms,
                "state": summary.power_state.value if summary.power_state else None,
            }

        output[name] = sbc_result

    return jsonify(
        {
            "results": output,
            "count": len(output),
        }
    )


# --- Claim Endpoints ---


@api_bp.route("/claims", methods=["GET"])
def list_claims():
    """List all active claims."""
    claims = g.manager.list_active_claims()
    return jsonify({"claims": [c.to_dict() for c in claims], "count": len(claims)})


@api_bp.route("/claims/<sbc_name>", methods=["GET"])
def get_claim(sbc_name: str):
    """Get the current claim on an SBC (or 'claimed: false')."""
    from labctl.core.models import UnknownSBCError

    try:
        claim = g.manager.get_active_claim(sbc_name)
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404

    if claim is None:
        return jsonify({"sbc_name": sbc_name, "claimed": False})
    return jsonify({"sbc_name": sbc_name, "claimed": True, "claim": claim.to_dict()})


@api_bp.route("/claims/<sbc_name>/history", methods=["GET"])
def get_claim_history(sbc_name: str):
    """Past claims for an SBC."""
    from labctl.core.models import UnknownSBCError

    limit = request.args.get("limit", 20, type=int)
    try:
        history = g.manager.list_claim_history(sbc_name, limit=limit)
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    return jsonify({"history": [c.to_dict() for c in history]})


@api_bp.route("/claims/<sbc_name>/custody", methods=["GET"])
def get_custody(sbc_name: str) -> ResponseReturnValue:
    """What labctl recorded about an SBC since a custody holder's last
    claim on it ended (#84 §5): the full custody block, plus ``sbc_name``.

    Query params:
      custody_id=X  Whose custody (default: the caller's: its open
                    claim's custody_id when it holds the board, else
                    ``api:<user>``, as a claim over REST records it).
      since=TS      ISO-8601 timestamp (with an offset, or UTC) to report
                    from instead of the last release (blank: none).

    Only activity recorded through labctl is reported, not changes over
    SSH to the board's OS, direct ser2net connections, or at the bench.
    """
    from labctl.core.custody import custody_identity
    from labctl.core.models import InvalidCustodyIdError, UnknownSBCError

    custody_id = request.args.get("custody_id")
    if custody_id is None or not custody_id.strip():
        # Yours, by the rule every surface follows: your open claim's
        # custody_id when you hold the board (this claim session), else
        # the activity actor (api:<user>).
        try:
            held = g.manager.get_open_claim(sbc_name)
        except Exception:  # noqa: BLE001 - an unknown board: reported below
            held = None
        custody_id, _ = custody_identity(
            held,
            held is not None and held.session_id == claims.web_actor().session_id,
            None,
            audit.current_actor(),
        )
    since = request.args.get("since")
    if since is not None and not since.strip():
        since = None  # blank means none, as a blank custody_id does
    try:
        block = g.manager.get_custody(
            sbc_name,
            custody_id,
            since=since,
            full=True,
            retention_days=g.config.claims.auto_prune_released_after_days,
        )
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except InvalidCustodyIdError as exc:  # a ValueError: caught first
        return jsonify({"error": "invalid_custody_id", "message": str(exc)}), 400
    except ValueError as exc:
        return jsonify({"error": "invalid_since", "message": str(exc)}), 400
    return jsonify({"sbc_name": sbc_name, **block})


def _claim_custody(sbc_name: str, custody_id: str | None) -> dict:
    """The compact custody block a claim response carries (#84 §3), for
    the caller's custody identity: ``custody_id``, else its default (the
    activity actor, ``api:<user>``). On already_claimed that can differ
    from the held claim's own custody_id, which is kept.

    The claim is already made (or held): if the custody lookup fails, the
    block says why (``error``, ``message``) instead of failing the
    request."""
    from labctl.core.models import UnknownSBCError

    try:
        return g.manager.get_custody(
            sbc_name,
            custody_id or audit.current_actor(),
            retention_days=g.config.claims.auto_prune_released_after_days,
        )
    except UnknownSBCError as exc:
        return {"error": "unknown_sbc", "message": str(exc)}
    except Exception as exc:  # the claim stands; say why custody is missing
        logger.warning("Custody of '%s' unavailable", sbc_name, exc_info=True)
        return {"error": "custody_unavailable", "message": str(exc)}


def _duration_seconds(value):
    """Minutes from a request body as seconds within the configured bounds,
    or an error response."""
    claims_config = g.config.claims
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        value = None
    try:
        duration_s = int(value) * 60
    except (TypeError, ValueError):
        return None, (
            jsonify(
                {
                    "error": "invalid_duration",
                    "message": "duration_minutes must be a whole number",
                }
            ),
            400,
        )
    min_s = claims_config.min_duration_minutes * 60
    max_s = claims_config.max_duration_minutes * 60
    if duration_s < min_s or duration_s > max_s:
        return None, (
            jsonify(
                {
                    "error": "duration_out_of_bounds",
                    "message": (
                        f"Duration {duration_s // 60}m is outside "
                        f"[{claims_config.min_duration_minutes}m, "
                        f"{claims_config.max_duration_minutes}m]"
                    ),
                }
            ),
            400,
        )
    return duration_s, None


def _json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


_FORM = "application/x-www-form-urlencoded"
_MULTIPART = "multipart/form-data"
# The fields a release statement has (#84 §2).
_STATEMENT_FIELDS = ("summary", "functional_state", "functional", "fingerprint")


def _claim_request_body(form_fields: tuple) -> tuple[dict | None, str]:
    """The body of a claim or release request (#85), one rule for both:
    ``(fields, "")``, or ``(None, why)`` when the request is refused.

    A JSON body is read whatever its content type (curl's ``-d`` sends
    JSON as a form). An empty body, ``null`` or ``{}`` gives no fields.
    A form (urlencoded or multipart) that isn't JSON is not read, as
    before #85, so it gives no fields too, unless it carries one of
    ``form_fields`` (a custody_id, a release statement): that would be
    silently dropped, so it is refused (``why`` ``"form"``). Anything else
    that isn't a JSON object (a JSON array, string or number, other text)
    is refused (``why`` ``"not_object"``)."""
    if request.mimetype == _MULTIPART:
        keys = set(request.form) | set(request.files)
        return (None, "form") if keys & set(form_fields) else ({}, "")
    raw = request.get_data(cache=True).strip()
    if not raw:
        return {}, ""
    data = request.get_json(force=True, silent=True)
    if isinstance(data, dict):
        return data, ""
    if data is None and raw == b"null":
        return {}, ""
    if data is None and request.mimetype == _FORM:
        keys = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        return (None, "form") if set(keys) & set(form_fields) else ({}, "")
    return None, "not_object"


def _form_fields_sent(form_fields: tuple) -> list[str]:
    """Which of ``form_fields`` a form body carries, in their order, for
    the message of a form _claim_request_body refused (so it names only
    what the caller sent)."""
    if request.mimetype == _MULTIPART:
        keys = set(request.form) | set(request.files)
    else:
        raw = request.get_data(cache=True).decode("utf-8", "replace")
        keys = set(parse_qs(raw.strip(), keep_blank_values=True))
    return [f for f in form_fields if f in keys] or list(form_fields)


def _refused_body(
    error: str, why: str, fields: str, nothing_done: str
) -> tuple[Response, int]:
    """The 400 for a body _claim_request_body refuses."""
    if why == "form":
        message = f"Send {fields} as JSON: a form body is not read."
    else:
        message = "The body must be a JSON object (or empty)."
    return (
        jsonify(
            {"error": error, "field": "body", "message": f"{message} {nothing_done}"}
        ),
        400,
    )


def _invalid_claim_text(exc, nothing_done: str) -> tuple[Response, int]:
    """The 400 for an InvalidClaimTextError (#115)."""
    return (
        jsonify(
            {
                "error": exc.code,
                "field": exc.field,
                "message": f"{exc}. {nothing_done}",
            }
        ),
        400,
    )


@api_bp.route("/claims/<sbc_name>", methods=["POST"])
def create_claim(sbc_name: str):
    """Claim exclusive access to an SBC.

    The claim belongs to the caller's user (with auth), so their other
    sessions (the web UI, MCP over HTTP) count as holding it too.

    ``custody_id`` (optional) is who the caller is for custody (#84 §1;
    default: its activity-log actor, ``api:<user>``). It grants no claim
    rights. The response's ``custody`` says what labctl recorded about
    the board since that identity's last claim on it ended.

    ``acknowledge_nonfunctional`` (optional, a JSON boolean; anything
    else is ``400 invalid_acknowledge_nonfunctional``): on a board that
    requires an acknowledgement (``custody_ack_required``) after its last
    release said ``functional: no``, a claim without it is ``409
    nonfunctional_unacknowledged`` with ``last_release`` and the custody
    block, recorded as a claim refusal; with it the claim is made, the
    acknowledgement recorded in the activity log, and the response says
    ``acknowledged_nonfunctional: true``. Elsewhere it is ignored (#84 §7).

    The body is read as JSON whatever its content type; empty, ``null``
    or ``{}`` means the defaults. A form body is not read (as before
    #85: the defaults), but one carrying ``custody_id`` or
    ``acknowledge_nonfunctional`` is refused. Those and any other body
    that isn't a JSON object are ``400 invalid_request`` (``field``
    ``body``), and nothing is claimed. A ``reason`` or ``agent_name`` with
    no UTF-8 form (a lone surrogate) is ``400 invalid_claim_text`` with
    ``field``.
    """
    from labctl.actuators.runtime import ChannelBusyError
    from labctl.core.models import (
        ClaimConflict,
        InvalidClaimTextError,
        InvalidCustodyIdError,
        NonfunctionalUnacknowledgedError,
        UnknownSBCError,
        check_claim_text,
        validate_custody_id,
    )

    form_fields = ("custody_id", "acknowledge_nonfunctional")
    data, why = _claim_request_body(form_fields)
    if data is None:
        return _refused_body(
            "invalid_request",
            why,
            " and ".join(_form_fields_sent(form_fields)),
            "Nothing was claimed.",
        )
    acknowledge = data.get("acknowledge_nonfunctional", False)
    if not isinstance(acknowledge, bool):
        return (
            jsonify(
                {
                    "error": "invalid_acknowledge_nonfunctional",
                    "field": "acknowledge_nonfunctional",
                    "message": (
                        "acknowledge_nonfunctional must be a JSON boolean "
                        "(true or false). Nothing was claimed."
                    ),
                }
            ),
            400,
        )
    # Checked first: an invalid custody_id claims nothing.
    try:
        custody_id = validate_custody_id(data.get("custody_id"))
    except InvalidCustodyIdError as exc:
        return (
            jsonify(
                {
                    "error": "invalid_custody_id",
                    "message": f"{exc}. Nothing was claimed.",
                }
            ),
            400,
        )
    config = g.config
    duration_s, error = _duration_seconds(
        data.get("duration_minutes", config.claims.default_duration_minutes)
    )
    if error:
        return error
    reason = data.get("reason") or "web claim"
    agent_name = data.get("agent_name")
    if agent_name is None:
        agent_name = ""
    if not isinstance(reason, str) or not isinstance(agent_name, str):
        return jsonify({"error": "reason and agent_name must be strings"}), 400
    try:
        check_claim_text(reason=reason, agent_name=agent_name)
    except InvalidClaimTextError as exc:
        return _invalid_claim_text(exc, "Nothing was claimed.")
    agent_name = agent_name.strip()
    if not agent_name:
        # Without auth there is no user to name the claim after.
        if config.claims.require_agent_name and not claims.web_actor().owner:
            return (
                jsonify(
                    {
                        "error": "agent_name_required",
                        "message": (
                            "This lab requires claims to name the agent "
                            "(claims.require_agent_name): send agent_name"
                        ),
                    }
                ),
                400,
            )
        agent_name = claims.web_user_name()

    manager = g.manager
    actor = claims.web_actor()
    grace = config.claims.grace_period_seconds

    def already_claimed(claim):
        from labctl.core.custody import custody_identity

        identity, note = custody_identity(
            claim,
            claim.session_id == actor.session_id,
            custody_id,
            audit.current_actor(),
        )
        body = {
            "error": "already_claimed",
            "sbc_name": sbc_name,
            "message": (
                f"You already hold the claim on '{sbc_name}'; extend it "
                f"with POST /api/claims/{sbc_name}/renew"
            ),
            "claim": claim.to_dict(),
            # The caller's own claim is the same claim session's
            # (custody_identity has the rule and the note).
            "custody": _claim_custody(sbc_name, identity),
        }
        if note:
            body["note"] = note
        return jsonify(body), 409

    try:
        if config.claims.enabled:
            own = manager.get_open_claim(sbc_name)
            if own is not None and own.is_active and actor.holds(own):
                return already_claimed(own)
            # The board's own holder, or another user's claim on a board
            # sharing its hardware (the new claim would let the caller
            # drive that board).
            blocking = manager.new_claim_conflict(sbc_name, actor, grace)
            if blocking is not None:
                return (
                    jsonify(
                        claims.claimed_error(sbc_name, blocking, override_hint=False)
                    ),
                    409,
                )
        claim = manager.claim_sbc(
            sbc_name=sbc_name,
            agent_name=agent_name,
            session_id=actor.session_id,
            session_kind="web",
            duration_seconds=duration_s,
            reason=reason,
            grace_seconds=grace,
            owner=actor.owner,
            custody_id=custody_id,
            default_custody_id=audit.current_actor(),
            acknowledge_nonfunctional=acknowledge,
        )
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except NonfunctionalUnacknowledgedError as exc:
        return _nonfunctional_refusal(exc, custody_id)
    except ClaimConflict as exc:
        if actor.holds(exc.claim):
            return already_claimed(exc.claim)
        return (
            jsonify(claims.claimed_error(sbc_name, exc.claim, override_hint=False)),
            409,
        )
    except ChannelBusyError as exc:
        return jsonify({"error": "channel_busy", "message": str(exc)}), 409

    body = {
        "status": "claimed",
        "claim": claim.to_dict(),
        "custody": _claim_custody(sbc_name, custody_id),
    }
    if claim.acknowledged_release is not None:
        # Only when the acknowledgement was needed (#84 §7).
        body["acknowledged_nonfunctional"] = True
    return jsonify(body), 201


def _nonfunctional_refusal(exc, custody_id: str | None) -> tuple[Response, int]:
    """``409 nonfunctional_unacknowledged`` (#84 §7): the board requires
    an acknowledgement after its last release said ``functional: no``.
    Recorded as a claim refusal. The custody block is the one the claim
    would have carried (for ``custody_id``, else ``api:<user>``); a failed
    lookup says why in it, and the refusal stands."""
    g.manager.record_claim_refusal(
        exc.sbc_name,
        "nonfunctional_unacknowledged",
        attempted=f"{request.method} {request.path}",
        released_claim=exc.release.claim_id,
    )
    return (
        jsonify(
            {
                "error": "nonfunctional_unacknowledged",
                "message": exc.message_for('"acknowledge_nonfunctional": true'),
                "sbc_name": exc.sbc_name,
                "last_release": exc.release.to_dict(),
                "custody": _claim_custody(exc.sbc_name, custody_id),
            }
        ),
        409,
    )


@api_bp.route("/claims/<sbc_name>/release", methods=["POST"])
def release_claim(sbc_name: str):
    """Release a claim (the caller's user must hold it).

    The optional release statement (#84 §2) is shown to the board's next
    holder: ``summary`` (at most 2048 bytes as UTF-8), ``functional_state``
    (1024), ``functional`` (``yes``/``no``/``unknown``, the default) and
    ``fingerprint`` (an object of string values: at most 32 keys and 2048
    bytes as compact JSON). An invalid one is ``400
    invalid_release_statement`` (with ``field``) and nothing is released;
    so is a body that isn't a JSON object (``field`` ``body``). The body
    is read as JSON whatever its content type; empty, ``null`` or ``{}``
    releases with no statement. A form body is not read (as before #85:
    it releases with no statement), unless it carries a statement field:
    that is refused (send the statement as JSON).
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidReleaseStatementError,
        NotClaimantError,
        ReleaseStatement,
        UnknownSBCError,
    )

    data, why = _claim_request_body(_STATEMENT_FIELDS)
    if data is None:
        return _refused_body(
            "invalid_release_statement",
            why,
            "the release statement",
            "Nothing was released.",
        )
    try:
        statement = ReleaseStatement(
            summary=data.get("summary"),
            functional_state=data.get("functional_state"),
            functional=data.get("functional"),
            fingerprint=data.get("fingerprint"),
        )
    except InvalidReleaseStatementError as exc:
        return (
            jsonify(
                {
                    "error": "invalid_release_statement",
                    "field": exc.field,
                    "message": f"{exc}. Nothing was released.",
                }
            ),
            400,
        )
    actor = claims.web_actor()
    try:
        released = g.manager.release_claim(
            sbc_name,
            actor.session_id,
            owner=actor.owner,
            released_by=claims.web_user_name(),
            statement=statement,
        )
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except ClaimNotFoundError:
        return jsonify({"error": "claim_not_found"}), 404
    except NotClaimantError:
        g.manager.record_not_claimant(sbc_name, f"{request.method} {request.path}")
        return jsonify({"error": "not_claimant"}), 403
    return jsonify(
        {
            "status": "released",
            "statement": released.statement_dict(),
            "observed": released.release_observed,
        }
    )


# The fields of a declared change (#86).
_CHANGE_FIELDS = ("category", "description", "revert_hint")


@api_bp.route("/claims/<sbc_name>/changes", methods=["POST"])
def record_change(sbc_name: str):
    """Declare a change the caller made to a board it holds (#84 §4).

    ``category`` (one of ``software``, ``boot``, ``storage``,
    ``firmware``, ``config``, ``hardware``, ``other``), ``description``
    (at most 1024 bytes as UTF-8) and ``revert_hint`` (optional, 1024).
    The caller's user must hold the claim (any of its sessions, D013).
    Later holders see the change under this claim in their custody block.

    ``201`` with the stored change. Refused, with nothing recorded: ``400
    invalid_category`` (with ``valid_categories``), ``400 invalid_change``
    (with ``field``; ``body`` for a body that isn't a JSON object, or a
    form carrying a change field: send it as JSON), ``404`` for an
    unknown board or ``claim_not_found``, ``403 not_claimant``, ``409
    too_many_changes``. The body is read as JSON whatever its content
    type (D016 decision 10).
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidCategoryError,
        InvalidChangeError,
        NotClaimantError,
        TooManyChangesError,
        UnknownSBCError,
    )

    data, why = _claim_request_body(_CHANGE_FIELDS)
    if data is None:
        return _refused_body(
            "invalid_change", why, "the change", "Nothing was recorded."
        )
    actor = claims.web_actor()
    try:
        change = g.manager.record_change(
            sbc_name,
            actor.session_id,
            data.get("category"),
            data.get("description"),
            data.get("revert_hint"),
            owner=actor.owner,
        )
    except InvalidChangeError as exc:
        body = {
            "error": exc.code,
            "field": exc.field,
            "message": f"{exc}. Nothing was recorded.",
        }
        if isinstance(exc, InvalidCategoryError):
            body["valid_categories"] = exc.valid_categories
        return jsonify(body), 400
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except ClaimNotFoundError:
        return jsonify({"error": "claim_not_found"}), 404
    except NotClaimantError:
        g.manager.record_not_claimant(sbc_name, f"{request.method} {request.path}")
        return jsonify({"error": "not_claimant"}), 403
    except TooManyChangesError as exc:
        return (
            jsonify(
                {
                    "error": exc.code,
                    "message": exc.text(
                        f"the summary field of POST /api/claims/{sbc_name}/release"
                    ),
                    "limit": exc.limit,
                }
            ),
            409,
        )
    return (
        jsonify(
            {"status": "recorded", "sbc_name": sbc_name, "change": change.to_dict()}
        ),
        201,
    )


@api_bp.route("/claims/<sbc_name>/renew", methods=["POST"])
def renew_claim(sbc_name: str):
    """Renew / extend a claim (the caller's user must hold it)."""
    from labctl.core.models import (
        ClaimNotFoundError,
        NotClaimantError,
        UnknownSBCError,
    )

    data = _json_body()
    duration_s = None
    if data.get("duration_minutes") is not None:
        duration_s, error = _duration_seconds(data["duration_minutes"])
        if error:
            return error
    actor = claims.web_actor()
    try:
        claim = g.manager.renew_claim(
            sbc_name, actor.session_id, duration_seconds=duration_s, owner=actor.owner
        )
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except ClaimNotFoundError:
        return jsonify({"error": "claim_not_found"}), 404
    except NotClaimantError:
        g.manager.record_not_claimant(sbc_name, f"{request.method} {request.path}")
        return jsonify({"error": "not_claimant"}), 403
    body = {"status": "renewed", "claim": claim.to_dict()}
    if claim.session_held and duration_s is not None:
        # An MCP session claim (#73): renewing it is a heartbeat; its
        # duration is the session's heartbeat window.
        body["note"] = (
            "This claim is held for its MCP session, so duration_minutes was "
            "not applied (it expires claims.session_timeout_minutes after the "
            "session's last heartbeat)"
        )
    return jsonify(body)


@api_bp.route("/claims/<sbc_name>/force-release", methods=["POST"])
def force_release_claim(sbc_name: str):
    """Operator override — forcibly release a claim (operators only)."""
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidClaimTextError,
        UnknownSBCError,
    )

    if not claims.web_actor().operator:
        g.manager.record_override_refusal(sbc_name, f"{request.method} {request.path}")
        return (
            jsonify(
                {
                    "error": "not_operator",
                    "sbc_name": sbc_name,
                    "message": (
                        "Only operators may force-release a claim; your user "
                        "has role 'agent'."
                    ),
                    "hints": [
                        f"Ask for it: POST /api/claims/{sbc_name}/request-release"
                    ],
                }
            ),
            403,
        )
    data = _json_body()
    reason = data.get("reason") or "operator force-release via web"
    try:
        released = g.manager.force_release_claim(
            sbc_name, str(reason), released_by=claims.web_user_name()
        )
    except InvalidClaimTextError as exc:
        return _invalid_claim_text(exc, "Nothing was released.")
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except ClaimNotFoundError:
        return jsonify({"error": "claim_not_found"}), 404
    return jsonify({"status": "force_released", "was_held_by": released.agent_name})


@api_bp.route("/claims/<sbc_name>/request-release", methods=["POST"])
def request_release(sbc_name: str):
    """Politely ask the claimant to release."""
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidClaimTextError,
        UnknownSBCError,
    )

    data = _json_body()
    reason = data.get("reason") or "web request"
    try:
        g.manager.record_release_request(
            sbc_name, requested_by=claims.web_user_name(), reason=str(reason)
        )
    except InvalidClaimTextError as exc:
        return _invalid_claim_text(exc, "Nothing was recorded.")
    except UnknownSBCError:
        return jsonify({"error": f"SBC '{sbc_name}' not found"}), 404
    except ClaimNotFoundError:
        return jsonify({"error": "claim_not_found"}), 404
    return jsonify({"status": "request_recorded"})


# --- Activity Stream Endpoints ---


@api_bp.route("/activity", methods=["GET"])
def list_activity():
    """List recent activity events, newest first.

    Query params:
      limit=N       Max events (default 50, max 1000).
      sbc=X         Filter by entity_name.
      actor=X       Filter by actor (exact match).
      source=X      cli | mcp | api | web | daemon | internal.
      agent=X       Filter by MCP agent name (exact match).
      result=X      ok | error | forbidden | interrupted.
      since=TS      ISO timestamp lower bound; without an offset it is
                    UTC (as stored), e.g. 2026-11-01T09:00:00Z or
                    2026-11-01T01:00:00-08:00.
      after_id=N    Only events with id > N (for long polling).
    """
    try:
        limit = min(int(request.args.get("limit", 50)), 1000)
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400

    since = request.args.get("since")
    after_id = request.args.get("after_id")
    if after_id:
        try:
            after_id_int = int(after_id)
        except ValueError:
            return jsonify({"error": "after_id must be an integer"}), 400
    else:
        after_id_int = None

    try:
        events = audit.query_events(
            g.manager.db,
            limit=limit,
            sbc=request.args.get("sbc"),
            actor=request.args.get("actor"),
            source=request.args.get("source"),
            result=request.args.get("result"),
            since=since,
            after_id=after_id_int,
            agent=request.args.get("agent"),
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"events": events, "count": len(events)})
