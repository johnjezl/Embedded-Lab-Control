"""Unit tests for power control module."""

import logging
import sys
import types
from unittest.mock import Mock, patch

import pytest

from labctl.core.models import PlugType, PowerPlug
from labctl.power.base import PowerController, PowerState, get_controller
from labctl.power.shelly import ShellyController
from labctl.power.tasmota import TasmotaController


class TestPowerState:
    """Tests for PowerState enum."""

    def test_power_states(self):
        """Test power state values."""
        assert PowerState.ON.value == "on"
        assert PowerState.OFF.value == "off"
        assert PowerState.UNKNOWN.value == "unknown"


class TestGetController:
    """Tests for controller factory function."""

    def test_get_tasmota_controller(self):
        """Test creating Tasmota controller."""
        controller = get_controller(PlugType.TASMOTA, "192.168.1.50")
        assert isinstance(controller, TasmotaController)
        assert controller.address == "192.168.1.50"
        assert controller.plug_index == 1

    def test_get_shelly_controller(self):
        """Test creating Shelly controller."""
        controller = get_controller(PlugType.SHELLY, "192.168.1.51", plug_index=2)
        assert isinstance(controller, ShellyController)
        assert controller.address == "192.168.1.51"
        assert controller.plug_index == 2

    def test_get_controller_with_timeout(self):
        """Test creating controller with custom timeout."""
        controller = get_controller(PlugType.TASMOTA, "192.168.1.50", timeout=10.0)
        assert controller.timeout == 10.0


class TestPowerControllerFromPlug:
    """Tests for PowerController.from_plug class method."""

    def test_from_plug_tasmota(self):
        """Test creating controller from PowerPlug model."""
        plug = PowerPlug(
            id=1,
            sbc_id=1,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.50",
            plug_index=1,
        )
        controller = PowerController.from_plug(plug)
        assert isinstance(controller, TasmotaController)
        assert controller.address == "192.168.1.50"

    def test_from_plug_with_index(self):
        """Test creating controller with plug index."""
        plug = PowerPlug(
            id=1,
            sbc_id=1,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.50",
            plug_index=3,
        )
        controller = PowerController.from_plug(plug)
        assert controller.plug_index == 3


class TestTasmotaController:
    """Tests for Tasmota power controller."""

    @patch("labctl.power.tasmota.requests.get")
    def test_power_on_success(self, mock_get):
        """Test successful power on."""
        mock_response = Mock()
        mock_response.json.return_value = {"POWER": "ON"}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = TasmotaController("192.168.1.50")
        result = controller.power_on()

        assert result is True
        mock_get.assert_called_once()
        call_args = mock_get.call_args
        assert "192.168.1.50" in call_args[0][0]
        assert call_args[1]["params"]["cmnd"] == "Power1 On"

    @patch("labctl.power.tasmota.requests.get")
    def test_power_off_success(self, mock_get):
        """Test successful power off."""
        mock_response = Mock()
        mock_response.json.return_value = {"POWER": "OFF"}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = TasmotaController("192.168.1.50")
        result = controller.power_off()

        assert result is True

    @patch("labctl.power.tasmota.requests.get")
    def test_get_state_on(self, mock_get):
        """Test getting ON state."""
        mock_response = Mock()
        mock_response.json.return_value = {"POWER": "ON"}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = TasmotaController("192.168.1.50")
        state = controller.get_state()

        assert state == PowerState.ON

    @patch("labctl.power.tasmota.requests.get")
    def test_get_state_off(self, mock_get):
        """Test getting OFF state."""
        mock_response = Mock()
        mock_response.json.return_value = {"POWER": "OFF"}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = TasmotaController("192.168.1.50")
        state = controller.get_state()

        assert state == PowerState.OFF

    @patch("labctl.power.tasmota.requests.get")
    def test_get_state_unknown_on_error(self, mock_get):
        """Test getting UNKNOWN state on connection error."""
        mock_get.side_effect = Exception("Connection failed")

        controller = TasmotaController("192.168.1.50")
        state = controller.get_state()

        assert state == PowerState.UNKNOWN

    @patch("labctl.power.tasmota.requests.get")
    def test_multi_relay_device(self, mock_get):
        """Test controlling specific relay on multi-relay device."""
        mock_response = Mock()
        mock_response.json.return_value = {"POWER2": "ON"}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = TasmotaController("192.168.1.50", plug_index=2)
        result = controller.power_on()

        assert result is True
        call_args = mock_get.call_args
        assert call_args[1]["params"]["cmnd"] == "Power2 On"

    @patch("labctl.power.tasmota.requests.get")
    def test_power_on_failure(self, mock_get):
        """Test power on returns False on failure."""
        mock_get.return_value = None
        mock_get.side_effect = Exception("Connection failed")

        controller = TasmotaController("192.168.1.50")
        result = controller.power_on()

        assert result is False

    @patch("labctl.power.tasmota.requests.get")
    def test_failure_logs_warning(self, mock_get, caplog):
        """Test that connection failure logs a warning."""
        mock_get.side_effect = ConnectionError("Network unreachable")

        controller = TasmotaController("192.168.1.50")
        with caplog.at_level(logging.WARNING, logger="labctl.power.tasmota"):
            controller.power_on()

        assert any("Tasmota command" in r.message for r in caplog.records)
        assert any("192.168.1.50" in r.message for r in caplog.records)


class TestShellyController:
    """Tests for Shelly power controller."""

    @patch("labctl.power.shelly.requests.get")
    def test_power_on_success(self, mock_get):
        """Test successful power on."""
        mock_response = Mock()
        mock_response.json.return_value = {"ison": True}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = ShellyController("192.168.1.51")
        result = controller.power_on()

        assert result is True
        call_args = mock_get.call_args
        assert "relay/0" in call_args[0][0]
        assert call_args[1]["params"]["turn"] == "on"

    @patch("labctl.power.shelly.requests.get")
    def test_power_off_success(self, mock_get):
        """Test successful power off."""
        mock_response = Mock()
        mock_response.json.return_value = {"ison": False}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = ShellyController("192.168.1.51")
        result = controller.power_off()

        assert result is True

    @patch("labctl.power.shelly.requests.get")
    def test_get_state_on(self, mock_get):
        """Test getting ON state."""
        mock_response = Mock()
        mock_response.json.return_value = {"ison": True}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        controller = ShellyController("192.168.1.51")
        state = controller.get_state()

        assert state == PowerState.ON

    @patch("labctl.power.shelly.requests.get")
    def test_relay_index_conversion(self, mock_get):
        """Test 1-based to 0-based relay index conversion."""
        mock_response = Mock()
        mock_response.json.return_value = {"ison": True}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        # plug_index=2 should become relay/1
        controller = ShellyController("192.168.1.51", plug_index=2)
        controller.power_on()

        call_args = mock_get.call_args
        assert "relay/1" in call_args[0][0]

    @patch("labctl.power.shelly.requests.get")
    def test_failure_logs_warning(self, mock_get, caplog):
        """Test that connection failure logs a warning."""
        mock_get.side_effect = ConnectionError("Network unreachable")

        controller = ShellyController("192.168.1.51")
        with caplog.at_level(logging.WARNING, logger="labctl.power.shelly"):
            controller.power_on()

        assert any("Shelly request" in r.message for r in caplog.records)
        assert any("192.168.1.51" in r.message for r in caplog.records)

    @patch("labctl.power.shelly.requests.get")
    def test_power_on_failure(self, mock_get):
        """Test power on returns False on failure."""
        mock_get.side_effect = Exception("Connection failed")

        controller = ShellyController("192.168.1.51")
        result = controller.power_on()

        assert result is False


class TestPowerCycle:
    """Tests for power cycle functionality."""

    @patch("labctl.power.tasmota.requests.get")
    @patch("time.sleep")
    def test_power_cycle_success(self, mock_sleep, mock_get):
        """Test successful power cycle."""
        mock_response_off = Mock()
        mock_response_off.json.return_value = {"POWER": "OFF"}
        mock_response_off.raise_for_status = Mock()

        mock_response_on = Mock()
        mock_response_on.json.return_value = {"POWER": "ON"}
        mock_response_on.raise_for_status = Mock()

        mock_get.side_effect = [mock_response_off, mock_response_on]

        controller = TasmotaController("192.168.1.50")
        result = controller.power_cycle(delay=3.0)

        assert result is True
        mock_sleep.assert_called_once_with(3.0)
        assert mock_get.call_count == 2

    @patch("labctl.power.tasmota.requests.get")
    @patch("time.sleep")
    def test_power_cycle_default_delay(self, mock_sleep, mock_get):
        """Test power cycle uses 3.0s default delay."""
        mock_response_off = Mock()
        mock_response_off.json.return_value = {"POWER": "OFF"}
        mock_response_off.raise_for_status = Mock()

        mock_response_on = Mock()
        mock_response_on.json.return_value = {"POWER": "ON"}
        mock_response_on.raise_for_status = Mock()

        mock_get.side_effect = [mock_response_off, mock_response_on]

        controller = TasmotaController("192.168.1.50")
        controller.power_cycle()

        mock_sleep.assert_called_once_with(3.0)

    @patch("labctl.power.tasmota.requests.get")
    def test_power_cycle_fails_on_off_failure(self, mock_get):
        """Test power cycle fails if power_off fails."""
        mock_get.side_effect = Exception("Connection failed")

        controller = TasmotaController("192.168.1.50")
        result = controller.power_cycle()

        assert result is False


class TestKasaRetry:
    """Tests for Kasa controller retry behavior."""

    @patch("labctl.power.kasa.time.sleep")
    def test_retry_on_auth_error_with_delay(self, mock_sleep):
        """Test that Kasa retries twice with 2s delay on auth failure."""
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100")
        call_count = [0]

        async def _failing_coro(device, target):
            call_count[0] += 1
            raise Exception("KLAP auth failed")

        with patch.object(
            controller, "_get_device", new_callable=AsyncMock
        ) as mock_dev:
            mock_device = Mock()
            mock_device.disconnect = AsyncMock()
            mock_dev.return_value = (mock_device, mock_device)

            with pytest.raises(RuntimeError, match="KLAP auth failed"):
                controller._run(_failing_coro, "power_on")

        # Default retries=2 → 3 total attempts, 2 sleeps between them.
        assert call_count[0] == 3
        assert mock_sleep.call_count == 2
        for call in mock_sleep.call_args_list:
            assert call.args == (2,)

    @patch("labctl.power.kasa.time.sleep")
    def test_retry_logs_warning_and_final_error(self, mock_sleep, caplog):
        """Retry attempts log at WARNING; exhausted retries log at ERROR."""
        import logging
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100")

        async def _failing_coro(device, target):
            raise Exception("KLAP auth failed")

        with patch.object(
            controller, "_get_device", new_callable=AsyncMock
        ) as mock_dev:
            mock_device = Mock()
            mock_device.disconnect = AsyncMock()
            mock_dev.return_value = (mock_device, mock_device)

            with caplog.at_level(logging.WARNING, logger="labctl.power.kasa"):
                with pytest.raises(RuntimeError):
                    controller._run(_failing_coro, "power_on")

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        # 2 retry attempts → 2 warnings; final failure → 1 error.
        assert len(warnings) == 2
        assert len(errors) == 1
        assert "retrying" in warnings[0].getMessage()
        assert "after 3 attempts" in errors[0].getMessage()

    @patch("labctl.power.kasa.time.sleep")
    def test_retry_success_logs_info(self, mock_sleep, caplog):
        """A retry that ultimately succeeds logs an INFO recovery line."""
        import logging
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100")
        call_count = [0]

        async def _flaky_coro(device, target):
            call_count[0] += 1
            if call_count[0] == 1:
                raise Exception("Auth error")
            return True

        with patch.object(
            controller, "_get_device", new_callable=AsyncMock
        ) as mock_dev:
            mock_device = Mock()
            mock_device.disconnect = AsyncMock()
            mock_dev.return_value = (mock_device, mock_device)

            with caplog.at_level(logging.INFO, logger="labctl.power.kasa"):
                result = controller._run(_flaky_coro, "power_on")

        assert result is True
        infos = [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and "succeeded on attempt" in r.getMessage()
        ]
        assert len(infos) == 1

    @patch("labctl.power.kasa.time.sleep")
    def test_retry_succeeds_on_second_attempt(self, mock_sleep):
        """Test that Kasa succeeds on retry after initial auth failure."""
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100")
        call_count = [0]

        async def _flaky_coro(device, target):
            call_count[0] += 1
            if call_count[0] == 1:
                raise Exception("Auth error")
            return True

        with patch.object(
            controller, "_get_device", new_callable=AsyncMock
        ) as mock_dev:
            mock_device = Mock()
            mock_device.disconnect = AsyncMock()
            mock_dev.return_value = (mock_device, mock_device)

            result = controller._run(_flaky_coro, "power_on")

        assert result is True
        assert call_count[0] == 2
        mock_sleep.assert_called_once_with(2)


class TestKasaKlapV2Hint:
    """A persistent AuthenticationError names the python-kasa < 0.12 cause."""

    @staticmethod
    def _fail_with(exc_cls, kasa_version, credentials=True):
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100", plug_index=2)

        async def _failing_coro(device, target):
            raise exc_cls("Device response did not match our challenge")

        with (
            patch.object(controller, "_get_device", new_callable=AsyncMock) as dev,
            patch("labctl.power.kasa.time.sleep"),
            patch("importlib.metadata.version", return_value=kasa_version),
            patch.object(
                controller,
                "_load_credentials",
                return_value=Mock() if credentials else None,
            ),
        ):
            mock_device = Mock()
            mock_device.disconnect = AsyncMock()
            dev.return_value = (mock_device, mock_device)
            with pytest.raises(RuntimeError) as excinfo:
                controller._run(_failing_coro, "power_on")
        return str(excinfo.value)

    def test_auth_error_on_old_python_kasa_names_the_upgrade(self):
        AuthenticationError = type("AuthenticationError", (Exception,), {})
        msg = self._fail_with(AuthenticationError, "0.10.2")
        assert "after 3 attempts" in msg
        assert "python-kasa 0.10.2 can't authenticate" in msg
        assert "python-kasa >= 0.12" in msg

    def test_no_hint_on_python_kasa_0_12(self):
        AuthenticationError = type("AuthenticationError", (Exception,), {})
        msg = self._fail_with(AuthenticationError, "0.12.0")
        assert "can't authenticate" not in msg

    def test_no_hint_without_credentials(self):
        AuthenticationError = type("AuthenticationError", (Exception,), {})
        msg = self._fail_with(AuthenticationError, "0.10.2", credentials=False)
        assert "after 3 attempts" in msg
        assert "can't authenticate" not in msg

    def test_no_hint_for_other_errors(self):
        msg = self._fail_with(TimeoutError, "0.10.2")
        assert "can't authenticate" not in msg

    def test_no_hint_when_version_unknown(self):
        from importlib.metadata import PackageNotFoundError

        from labctl.power.kasa import _klap_v2_hint

        with patch("importlib.metadata.version", side_effect=PackageNotFoundError("x")):
            assert _klap_v2_hint() == ""
        with patch("importlib.metadata.version", return_value="1.0b1"):
            assert _klap_v2_hint() == ""


class _FakeKasaIotProtocol:
    """Answers IOT queries from responses recorded on a real device.

    Each module/method in a request gets its recorded response (per
    child for ``context.child_ids``), or the device's "not supported"
    error. Writes (``set_relay_state``) succeed and every request is kept
    in ``requests``. A request naming several children raises
    AssertionError: the fake answers one child at a time (#93).
    """

    def __init__(self, fixture, host="192.168.1.100"):
        from kasa import (
            DeviceConfig,
            DeviceConnectionParameters,
            DeviceEncryptionType,
            DeviceFamily,
        )

        self.fixture = fixture
        self.requests = []
        self.closed = False
        # Device.host and .port read these.
        self._transport = types.SimpleNamespace(_host=host, _port=None)
        # Device.config reads this, as every real protocol has it. The
        # recorded HS300 (firmware 1.1.2) speaks KLAP login v2; python-kasa
        # 0.13 sizes its update queries by the encryption (#90).
        self.config = DeviceConfig(
            host,
            connection_type=DeviceConnectionParameters(
                DeviceFamily.IotSmartPlugSwitch,
                DeviceEncryptionType.Klap,
                login_version=2,
            ),
        )

    async def query(self, request, retry_count=3):
        import json

        if isinstance(request, str):
            request = json.loads(request)
        self.requests.append(request)
        child_ids = request.get("context", {}).get("child_ids")
        if child_ids and len(child_ids) > 1:
            raise AssertionError(
                "_FakeKasaIotProtocol answers one outlet per request, but this "
                f"one names {len(child_ids)}: {child_ids}. If python-kasa now "
                "batches outlets, teach the fake to answer each of them (#93)."
            )
        source = (
            self.fixture["children"][child_ids[0]]
            if child_ids
            else self.fixture["root"]
        )
        response = {}
        for module, methods in request.items():
            if module == "context":
                continue
            if module == "system" and "set_relay_state" in methods:
                response[module] = {"set_relay_state": {"err_code": 0}}
            elif module not in source:
                response[module] = {"err_code": -1, "err_msg": "module not support"}
            else:
                response[module] = {
                    method: source[module].get(
                        method, {"err_code": -2, "err_msg": "member not support"}
                    )
                    for method in methods
                }
        return response

    async def close(self):
        self.closed = True


class TestFakeKasaIotProtocol:
    def test_refuses_a_request_naming_several_outlets(self):
        """Answering with the first outlet's data would let the outlet-index
        tests pass while the controller reads the wrong outlet (#93)."""
        import asyncio

        fixture = TestKasaReadPower._fixture()
        protocol = _FakeKasaIotProtocol(fixture)
        first, second = sorted(fixture["children"])[:2]

        def request(*child_ids):
            return {
                "emeter": {"get_realtime": {}},
                "context": {"child_ids": list(child_ids)},
            }

        with pytest.raises(AssertionError, match="one outlet per request.*names 2"):
            asyncio.run(protocol.query(request(first, second)))

        # One outlet at a time is still answered, each with its own data.
        for child_id in (first, second):
            answer = asyncio.run(protocol.query(request(child_id)))
            recorded = fixture["children"][child_id]["emeter"]["get_realtime"]
            assert answer == {"emeter": {"get_realtime": recorded}}


@pytest.fixture
def no_system_zones():
    """As if the host had no time zone database (Ubuntu 24.04+ lacks the
    legacy names python-kasa 0.7.7 asks for, e.g. PST8PDT): zoneinfo can
    only use the tzdata package. Caches are cleared so nothing loaded
    earlier hides a missing zone: zoneinfo's, python-kasa's, and labctl's
    per-host outlet states (a cached state means no device read at all)."""
    import zoneinfo

    from labctl.power import kasa as kasa_module

    def clear():
        kasa_module._clear_kasa_caches()
        zoneinfo.ZoneInfo.clear_cache()
        try:
            from kasa.cachedzoneinfo import CachedZoneInfo
        except ImportError:  # python-kasa without the cache
            return
        # Private to python-kasa (0.7.7 and 0.12): a zone it cached in an
        # earlier test would hide a missing one, so if it can't be cleared
        # this fixture must be updated rather than quietly not test that.
        cache = getattr(CachedZoneInfo, "_cache", None)
        if not callable(getattr(cache, "clear", None)):
            pytest.fail(
                "python-kasa's CachedZoneInfo has no clearable _cache: update "
                "no_system_zones to clear its zone cache"
            )
        cache.clear()

    clear()
    zoneinfo.reset_tzpath([])
    try:
        yield
    finally:
        zoneinfo.reset_tzpath()
        clear()


class TestKasaMissingTimeZone:
    @pytest.mark.parametrize("in_loop", [False, True], ids=["cli", "event-loop"])
    def test_reported_at_once_naming_tzdata(self, in_loop):
        """A host without the zone (an install from before the [kasa] extra
        brought tzdata): retrying can't help, so say what to install. Also
        from inside an event loop (the MCP server). The call runs on a
        thread of its own; its error comes back to the caller."""
        import asyncio
        import zoneinfo

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100", plug_index=1)
        calls = []

        async def lookup():
            calls.append(1)
            raise zoneinfo.ZoneInfoNotFoundError("No time zone found with key PST8PDT")

        def call():
            controller._run_async(lookup, "power_on")

        async def call_in_loop():
            call()

        with (
            patch("labctl.power.kasa.time.sleep") as sleep,
            pytest.raises(RuntimeError) as exc,
        ):
            if in_loop:
                asyncio.run(call_in_loop())
            else:
                call()
        assert len(calls) == 1
        sleep.assert_not_called()
        message = str(exc.value)
        assert "(No time zone found with key PST8PDT)" in message
        assert "as its owner (e.g. with sudo)" in message
        # The interpreter running labctl, not whichever pip is on PATH.
        assert f"{sys.executable} -m pip install tzdata " in message
        assert "pipx inject embedded-lab-control tzdata" in message
        # Never a reinstall of labctl itself (it would replace a checkout).
        assert "embedded-lab-control[" not in message


class TestKasaZoneFallback:
    """labctl gives python-kasa's IOT Time module the missing-zone fallback
    when it has none (#76): only then, only once, only what it relies on."""

    @staticmethod
    def _time_module(*, catches=False, timezone_attr=True, hook=None):
        """A stand-in for kasa.iot.modules.time. With ``catches``, its hook
        catches the error itself (0.11+); without, it raises it (0.7.7,
        0.10.x). The module imports ZoneInfoNotFoundError either way: what
        counts is the hook."""
        import zoneinfo
        from datetime import timezone

        module = types.ModuleType("kasa.iot.modules.time")
        module.ZoneInfoNotFoundError = zoneinfo.ZoneInfoNotFoundError

        async def lookup():  # python-kasa's get_timezone, for a missing zone
            raise zoneinfo.ZoneInfoNotFoundError("No time zone found with key X")

        async def missing_zone(self):  # 0.7.7, 0.10.x: the lookup raises
            self._timezone = await lookup()

        async def falls_back(self):  # what 0.11+ does, in short
            try:
                self._timezone = await lookup()
            except zoneinfo.ZoneInfoNotFoundError:
                self._timezone = timezone.utc

        attrs = {"_post_update_hook": hook or (falls_back if catches else missing_zone)}
        if timezone_attr:
            attrs["_timezone"] = timezone.utc
        module.Time = type("Time", (), attrs)
        return module

    @pytest.fixture
    def kasa_module(self):
        from labctl.power import kasa as kasa_module

        kasa_module._undo_zone_fallback()
        return kasa_module

    def _apply(self, kasa_module, module):
        with patch.dict(sys.modules, {"kasa.iot.modules.time": module}):
            kasa_module._tolerate_missing_device_zone()
        return module.Time

    def test_release_without_fallback_gets_it(self, kasa_module, caplog):
        """Like python-kasa 0.7.7 and 0.10.x, whatever the version number."""
        import asyncio
        from datetime import timezone

        Time = self._apply(kasa_module, self._time_module())
        device_time = Time()
        device_time._device = Mock(host="192.168.1.100")
        device_time._timezone = None
        with caplog.at_level(logging.INFO, logger="labctl.power.kasa"):
            asyncio.run(Time._post_update_hook(device_time))  # no error
        assert device_time._timezone is timezone.utc
        assert "192.168.1.100" in caplog.text and "(No time zone" in caplog.text
        # The exact fix: the Python package for this interpreter, or the
        # Debian/Ubuntu package with the legacy names (not "tzdata", which
        # is also the name of the system package already installed).
        assert f"{sys.executable} -m pip install tzdata" in caplog.text
        assert "tzdata-legacy" in caplog.text

    def test_done_only_once_the_patch_is_in(self, kasa_module):
        """A caller that sees the flag (without the lock) must find the
        patch installed: the flag isn't set while it's being installed."""
        module = self._time_module()
        seen = []

        def import_module(name):
            seen.append(kasa_module._zone_fallback_done)
            return module

        with patch("labctl.power.kasa.importlib.import_module", import_module):
            kasa_module._tolerate_missing_device_zone()
        assert seen == [False]
        assert kasa_module._zone_fallback_done
        assert hasattr(module.Time._post_update_hook, "_labctl_original")

    def test_hook_arguments_passed_through(self, kasa_module):
        """Whatever the hook takes, the wrapper forwards it."""
        import asyncio

        got = []

        async def hook(self, update_children=False, *, extra=None):
            got.append((update_children, extra))

        Time = self._apply(kasa_module, self._time_module(hook=hook))
        asyncio.run(Time._post_update_hook(Time(), True, extra=1))
        assert got == [(True, 1)]

    def test_logged_once_per_device(self, kasa_module, caplog):
        """Two strips in the same zone are both named, each once."""
        import asyncio

        Time = self._apply(kasa_module, self._time_module())
        with caplog.at_level(logging.DEBUG, logger="labctl.power.kasa"):
            for host in ("192.168.1.100", "192.168.1.101", "192.168.1.100"):
                device_time = Time()
                device_time._device = Mock(host=host)
                asyncio.run(Time._post_update_hook(device_time))
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert len(infos) == 2
        assert "192.168.1.100" in infos[0] and "192.168.1.101" in infos[1]

    def test_release_with_fallback_untouched(self, kasa_module):
        module = self._time_module(catches=True)
        before = module.Time._post_update_hook
        assert self._apply(kasa_module, module)._post_update_hook is before

    def test_module_importing_the_error_still_patched(self, kasa_module):
        """The module importing ZoneInfoNotFoundError (for another use)
        doesn't count: its hook still raises it, so it gets the fallback."""
        module = self._time_module()
        assert "ZoneInfoNotFoundError" in vars(module)
        before = module.Time._post_update_hook
        assert self._apply(kasa_module, module)._post_update_hook is not before

    def test_clear_caches_forgets_reported_zones(self, kasa_module):
        """The strip tests rely on it to see a zone's first (INFO) note."""
        kasa_module._zones_reported.add(("192.168.1.100", "x"))
        kasa_module._clear_kasa_caches()
        assert not kasa_module._zones_reported

    def test_unexpected_shape_untouched(self, kasa_module):
        """No ``_timezone`` to set: don't patch blindly."""
        module = self._time_module(timezone_attr=False)
        before = module.Time._post_update_hook
        assert self._apply(kasa_module, module)._post_update_hook is before

    def test_applied_once(self, kasa_module):
        module = self._time_module()
        wrapped = self._apply(kasa_module, module)._post_update_hook
        assert self._apply(kasa_module, module)._post_update_hook is wrapped

    def test_other_errors_not_swallowed(self, kasa_module):
        import asyncio

        async def broken(self):
            raise ValueError("bad data")

        Time = self._apply(kasa_module, self._time_module(hook=broken))
        with pytest.raises(ValueError, match="bad data"):
            asyncio.run(Time._post_update_hook(Time()))

    def test_undo_restores_the_original(self, kasa_module):
        module = self._time_module()
        original = module.Time._post_update_hook
        self._apply(kasa_module, module)
        with patch.dict(sys.modules, {"kasa.iot.modules.time": module}):
            kasa_module._undo_zone_fallback()
        assert module.Time._post_update_hook is original

    def test_installed_python_kasa(self, kasa_module):
        """The real one: 0.7.7 (Python 3.10) gets the fallback, 0.12
        (3.11+) catches the error itself and is left alone."""
        from kasa.iot.modules import time as time_module

        before = time_module.Time._post_update_hook
        kasa_module._tolerate_missing_device_zone()
        patched = time_module.Time._post_update_hook is not before
        assert patched is (sys.version_info < (3, 11))

    def test_without_python_kasa(self, kasa_module, absent_packages):
        absent_packages("kasa")
        kasa_module._tolerate_missing_device_zone()  # no error


class TestKasaStripDiscoveredAsPlug:
    """KLAP discovery types an HS300 as IotPlug; its outlets must survive.

    Uses responses recorded from the lab's HS300 (firmware 1.1.2) and
    python-kasa's real classes, discovered as IotPlug as on the device.
    """

    @staticmethod
    def _fixture():
        import json
        from pathlib import Path

        path = Path(__file__).parent.parent / "fixtures" / "kasa_hs300_fw112.json"
        return json.loads(path.read_text())

    def _controller(self, plug_index):
        from unittest.mock import AsyncMock

        from kasa.iot import IotPlug

        from labctl.power.kasa import KasaController

        protocol = _FakeKasaIotProtocol(self._fixture())
        discovered = IotPlug("192.168.1.100", protocol=protocol)
        controller = KasaController("192.168.1.100", plug_index=plug_index)
        patches = [
            patch(
                "kasa.Discover.discover_single",
                new_callable=AsyncMock,
                return_value=discovered,
            ),
            patch.object(controller, "_load_credentials", return_value=None),
            patch("labctl.power.kasa.time.sleep"),
        ]
        for p in patches:
            p.start()
        self._patches = patches
        return controller, protocol

    def teardown_method(self):
        for p in getattr(self, "_patches", []):
            p.stop()

    def test_selects_the_configured_outlet(self):
        import asyncio

        from kasa.iot import IotStrip

        controller, protocol = self._controller(plug_index=2)

        async def go():
            root, target = await controller._get_device()
            try:
                return type(root), len(root.children), target.alias
            finally:
                await root.disconnect()

        root_type, outlets, alias = asyncio.run(go())
        assert root_type is IotStrip
        assert outlets == 6
        assert alias == "Plug 2"
        assert protocol.closed

    def test_power_on_switches_only_that_outlet(self):
        controller, protocol = self._controller(plug_index=2)

        assert controller.power_on() is True

        writes = [r for r in protocol.requests if "set_relay_state" in str(r)]
        assert len(writes) == 1
        outlet_2 = sorted(self._fixture()["children"])[1]
        assert outlet_2.endswith("01")
        assert writes[0]["context"]["child_ids"] == [outlet_2]
        assert writes[0]["system"]["set_relay_state"] == {"state": 1}

    @pytest.mark.usefixtures("no_system_zones")
    def test_works_without_the_system_time_zone_database(self, caplog):
        """The recorded HS300 is in time zone index 6, which python-kasa
        0.7.7 (Python 3.10) loads as PST8PDT: the [kasa] extra's tzdata
        must provide it (#75). python-kasa 0.12 needs no zone here. The
        missing-zone fallback (#76) must not be what made it work: if
        tzdata didn't supply the zone, this would only look fine."""
        with caplog.at_level(logging.DEBUG, logger="labctl.power.kasa"):
            controller, protocol = self._controller(plug_index=1)
            assert controller.get_state() == PowerState.OFF  # as recorded
        assert protocol.requests, "answered from a cache, not the device"
        assert "time zone can't be loaded" not in caplog.text

    @pytest.mark.skipif(
        sys.version_info >= (3, 11),
        reason="python-kasa 0.7.7 (Python 3.10) loads the device's zone",
    )
    @pytest.mark.usefixtures("no_system_zones")
    def test_missing_zone_doesnt_stop_control(self, absent_packages, caplog):
        """#76: with no data for the strip's zone (no system database, no
        tzdata), python-kasa 0.7.7's refresh used to fail every call; with
        labctl's fallback the outlets are read and switched, the device's
        clock taken as UTC, and that is logged once."""
        absent_packages("tzdata")
        with caplog.at_level(logging.DEBUG, logger="labctl.power.kasa"):
            controller, protocol = self._controller(plug_index=1)
            assert controller.get_state() == PowerState.OFF  # as recorded
            from labctl.power.kasa import KasaController

            other = KasaController("192.168.1.100", plug_index=2)
            with patch.object(other, "_load_credentials", return_value=None):
                assert other.power_on() is True
        writes = [r for r in protocol.requests if "set_relay_state" in str(r)]
        assert len(writes) == 1
        notes = [
            r for r in caplog.records if "time zone can't be loaded" in r.getMessage()
        ]
        assert notes and "PST8PDT" in notes[0].getMessage()
        assert [r.levelno for r in notes][0] == logging.INFO
        assert all(r.levelno == logging.DEBUG for r in notes[1:])
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_reads_every_outlet_state(self):
        controller, protocol = self._controller(plug_index=1)
        # Outlet 3 on, the rest as recorded (off): catches a shifted or
        # root-only read.
        children = protocol.fixture["root"]["system"]["get_sysinfo"]["children"]
        assert children[2]["id"].endswith("02")
        children[2]["state"] = 1

        states = controller._fetch_all_outlet_states()

        assert states == {i: i == 3 for i in range(1, 7)}

    def test_legacy_discovery_skips_the_sysinfo_query(self):
        import asyncio
        from unittest.mock import AsyncMock

        from kasa.iot import IotStrip

        from labctl.power.kasa import KasaController

        protocol = _FakeKasaIotProtocol(self._fixture())
        sysinfo = {"system": protocol.fixture["root"]["system"]}
        # As legacy discovery returns it: class picked from the sysinfo.
        discovered = IotStrip("192.168.1.100", protocol=protocol)
        discovered.update_from_discover_info(sysinfo)
        controller = KasaController("192.168.1.100", plug_index=2)
        with (
            patch(
                "kasa.Discover.discover_single",
                new_callable=AsyncMock,
                return_value=discovered,
            ),
            patch.object(controller, "_load_credentials", return_value=None),
        ):
            device = asyncio.run(self._discover(controller))

        assert device is discovered
        assert {"system": {"get_sysinfo": {}}} not in protocol.requests

    @staticmethod
    async def _discover(controller):
        device = await controller._discover_and_update()
        await device.disconnect()
        return device

    def test_no_outlets_refuses_an_outlet_index(self):
        import asyncio
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100", plug_index=3)
        device = Mock(children=[])
        device.disconnect = AsyncMock()
        with patch.object(
            controller,
            "_discover_and_update",
            new_callable=AsyncMock,
            return_value=device,
        ):
            with pytest.raises(RuntimeError, match="reports no outlets"):
                asyncio.run(controller._get_device())
        device.disconnect.assert_awaited_once()
        device.turn_on.assert_not_called()

    def test_no_outlets_index_1_is_the_device(self):
        import asyncio
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100", plug_index=1)
        device = Mock(children=[])
        with patch.object(
            controller,
            "_discover_and_update",
            new_callable=AsyncMock,
            return_value=device,
        ):
            assert asyncio.run(controller._get_device()) == (device, device)

    @pytest.mark.parametrize("exc", [OSError("boom"), KeyboardInterrupt()])
    def test_update_failure_disconnects(self, exc):
        import asyncio
        from unittest.mock import AsyncMock

        from labctl.power.kasa import KasaController

        controller = KasaController("192.168.1.100")
        device = Mock()  # not an IotDevice: no sysinfo re-typing
        device.update = AsyncMock(side_effect=exc)
        device.disconnect = AsyncMock()
        with (
            patch(
                "kasa.Discover.discover_single",
                new_callable=AsyncMock,
                return_value=device,
            ),
            patch.object(controller, "_load_credentials", return_value=None),
        ):
            with pytest.raises(type(exc)):
                asyncio.run(controller._discover_and_update())
        device.disconnect.assert_awaited_once()


class TestKasaRunningLoopErrors:
    def test_kasa_error_survives_running_event_loop(self):
        """Inside a running loop (the MCP server) the driver's own error
        is reported, not an asyncio one."""
        import asyncio

        from labctl.power.kasa import KasaController

        controller = KasaController("10.0.0.5", plug_index=2)

        async def failing():
            raise RuntimeError("single-outlet plug")

        async def main():
            controller._run_async(failing, "power_on", retries=0)

        with pytest.raises(RuntimeError, match="single-outlet"):
            asyncio.run(main())


class TestKasaHostStateCache:
    """Per-host state cache eliminates parallel KLAP handshakes per cycle."""

    @pytest.fixture(autouse=True)
    def _clear_caches(self):
        from labctl.power import kasa as kasa_module

        kasa_module._clear_kasa_caches()
        yield
        kasa_module._clear_kasa_caches()

    def _patch_fetch(self, *, states_seq):
        """Return a context manager patching `_fetch_all_outlet_states`.

        ``states_seq`` is a list of dicts; each call pops one. Tests can
        inspect call_count via the returned mock.
        """
        from unittest.mock import patch as _patch

        calls = {"n": 0}

        def fake_fetch(self, deadline=None):
            i = calls["n"]
            calls["n"] += 1
            return states_seq[min(i, len(states_seq) - 1)]

        ctx = _patch.object(
            __import__("labctl.power.kasa", fromlist=["KasaController"]).KasaController,
            "_fetch_all_outlet_states",
            new=fake_fetch,
        )
        return ctx, calls

    def test_concurrent_callers_share_one_handshake(self):
        """6 outlets on one strip → one fetch, five cache hits."""
        import threading

        from labctl.power.kasa import KasaController

        host = "192.168.4.140"
        controllers = [KasaController(host, plug_index=i) for i in range(1, 7)]
        # The strip has 6 outlets; first fetch returns the full state map.
        ctx, calls = self._patch_fetch(
            states_seq=[{1: True, 2: False, 3: True, 4: False, 5: True, 6: False}]
        )

        results: list = [None] * len(controllers)
        threads: list[threading.Thread] = []

        def worker(i, c):
            results[i] = c.get_state()

        with ctx:
            for i, c in enumerate(controllers):
                threads.append(threading.Thread(target=worker, args=(i, c)))
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        from labctl.power.base import PowerState

        assert calls["n"] == 1, "expected exactly one device fetch for the strip"
        assert results == [
            PowerState.ON,
            PowerState.OFF,
            PowerState.ON,
            PowerState.OFF,
            PowerState.ON,
            PowerState.OFF,
        ]

    def test_cache_ttl_expires(self):
        from labctl.power.kasa import KasaController

        host = "10.0.0.50"
        ctx, calls = self._patch_fetch(states_seq=[{1: True}, {1: False}])

        with ctx:
            with patch("labctl.power.kasa.time.monotonic") as clock:
                c = KasaController(host)
                clock.return_value = 100.0
                assert c.get_state().value == "on"
                clock.return_value = 100.5
                assert c.get_state().value == "on"  # cache hit
                clock.return_value = 200.0
                assert c.get_state().value == "off"  # TTL expired → refetch

        assert calls["n"] == 2

    def test_different_hosts_do_not_share_cache(self):
        from labctl.power.kasa import KasaController

        ctx, calls = self._patch_fetch(states_seq=[{1: True}, {1: False}])
        with ctx:
            assert KasaController("10.0.0.1").get_state().value == "on"
            assert KasaController("10.0.0.2").get_state().value == "off"

        assert calls["n"] == 2

    def test_power_off_invalidates_cache(self):
        """A successful write drops the cache so the next read reflects it."""
        from labctl.power import kasa as kasa_module
        from labctl.power.kasa import KasaController

        host = "10.0.0.99"
        ctx_fetch, calls = self._patch_fetch(states_seq=[{1: True}, {1: False}])

        with ctx_fetch:
            c = KasaController(host)
            assert c.get_state().value == "on"
            assert calls["n"] == 1

            # Stub _run so power_off doesn't actually network — we only care
            # about the invalidation side effect.
            with patch.object(KasaController, "_run", return_value=True):
                assert c.power_off() is True

            # Cache must be empty now → second get_state refetches.
            assert kasa_module._read_cached_state(host, 1) is None
            assert c.get_state().value == "off"
            assert calls["n"] == 2

    def test_cache_miss_returns_unknown_for_absent_channel(self):
        """If the strip enumerates fewer channels than expected, fall to UNKNOWN."""
        from labctl.power.base import PowerState
        from labctl.power.kasa import KasaController

        ctx, _ = self._patch_fetch(states_seq=[{1: True, 2: False}])
        with ctx:
            assert (
                KasaController("10.0.0.10", plug_index=99).get_state()
                == PowerState.UNKNOWN
            )


class TestKasaCredentials:
    """Tests for Kasa credential loading behavior."""

    def test_kasa_credentials_loaded_once_per_process(self):
        """Repeated lookups should reuse cached credentials."""
        from labctl.power import kasa as kasa_module
        from labctl.power.kasa import KasaController

        kasa_module._get_cached_kasa_credentials.cache_clear()

        mock_config = Mock()
        mock_config.kasa.username = "user@example.com"
        mock_config.kasa.password = "secret"

        fake_kasa = types.SimpleNamespace(
            Credentials=lambda username, password: (username, password)
        )

        with patch.dict(sys.modules, {"kasa": fake_kasa}):
            with patch(
                "labctl.power.kasa.load_config", return_value=mock_config
            ) as mock_load:
                c1 = KasaController("192.168.1.100")
                c2 = KasaController("192.168.1.101")

                assert c1._load_credentials() == ("user@example.com", "secret")
                assert c2._load_credentials() == ("user@example.com", "secret")

        assert mock_load.call_count == 1


class TestKasaReadPower:
    """read_power (#94) on the lab's HS300, from its recorded responses."""

    @pytest.fixture(autouse=True)
    def _clear_caches(self):
        from labctl.power import kasa as kasa_module

        kasa_module._clear_kasa_caches()
        yield
        kasa_module._clear_kasa_caches()
        for p in getattr(self, "_patches", []):
            p.stop()

    @staticmethod
    def _fixture(metering=True):
        """The HS300 recording, with outlet 3 on and drawing what a booted
        Pi 5 drew on it (6.023 W, 119.627 V, 82 mA, 2026-12-07)."""
        fixture = TestKasaStripDiscoveredAsPlug._fixture()
        outlet_3 = sorted(fixture["children"])[2]
        fixture["children"][outlet_3]["emeter"]["get_realtime"].update(
            power_mw=6023, voltage_mv=119627, current_ma=82
        )
        sysinfo = fixture["root"]["system"]["get_sysinfo"]
        sysinfo["children"][2]["state"] = 1
        if not metering:
            sysinfo["feature"] = "TIM"  # no ENE: no energy meter
        return fixture

    def _controller(self, plug_index, fixture):
        from unittest.mock import AsyncMock

        from kasa.iot import IotPlug

        from labctl.power.kasa import KasaController

        protocol = _FakeKasaIotProtocol(fixture)
        discovered = IotPlug("192.168.1.100", protocol=protocol)
        controller = KasaController("192.168.1.100", plug_index=plug_index)
        self._patches = [
            patch(
                "kasa.Discover.discover_single",
                new_callable=AsyncMock,
                return_value=discovered,
            ),
            patch.object(controller, "_load_credentials", return_value=None),
            patch("labctl.power.kasa.time.sleep"),
        ]
        self._discover = self._patches[0].start()
        for p in self._patches[1:]:
            p.start()
        return controller, protocol

    def test_reads_the_configured_outlet(self):
        from labctl.core import timeutil

        controller, protocol = self._controller(3, self._fixture())
        before = timeutil.now()

        reading = controller.read_power()

        assert reading.watts == 6.023
        assert reading.volts == 119.627
        assert reading.amps == 0.082
        assert reading.outlet_on is True
        assert before <= reading.measured_at <= timeutil.now()
        assert reading.measured_at.tzinfo is not None
        assert protocol.closed

    def test_another_outlet_reads_its_own_meter(self):
        controller, _ = self._controller(2, self._fixture())

        reading = controller.read_power()

        assert reading.watts == 0.0
        assert reading.volts == 120.381  # outlet 2's own voltage
        assert reading.outlet_on is False

    def test_sends_no_writes(self):
        controller, protocol = self._controller(3, self._fixture())

        controller.read_power()

        assert not [r for r in protocol.requests if "set_" in str(r)]

    def test_device_without_a_meter_is_not_retried(self):
        from labctl.power.base import MeteringNotSupportedError

        controller, protocol = self._controller(3, self._fixture(metering=False))

        with pytest.raises(MeteringNotSupportedError, match="no energy meter"):
            controller.read_power()
        # One connection: the retry loop doesn't retry a missing meter.
        assert self._discover.await_count == 1
        assert protocol.closed

    def test_is_a_power_meter(self):
        from labctl.power.base import PowerMeter
        from labctl.power.kasa import KasaController

        assert isinstance(KasaController("192.168.1.100"), PowerMeter)

    def test_tasmota_and_shelly_are_not_power_meters(self):
        from labctl.power.base import PowerMeter

        assert not isinstance(TasmotaController("192.168.1.1"), PowerMeter)
        assert not isinstance(ShellyController("192.168.1.1"), PowerMeter)


class TestKasaReadPowerRequests:
    """read_power asks only for what it needs (#102 review): on a strip, a
    full update would cost one request per outlet plus usage statistics."""

    @pytest.fixture(autouse=True)
    def _clear_caches(self):
        from labctl.power import kasa as kasa_module

        kasa_module._clear_kasa_caches()
        yield
        kasa_module._clear_kasa_caches()
        for p in getattr(self, "_patches", []):
            p.stop()

    def _controller(self, fixture, plug_index=1, device=None):
        from unittest.mock import AsyncMock

        from kasa.iot import IotPlug

        from labctl.power.kasa import KasaController

        protocol = _FakeKasaIotProtocol(fixture)
        discovered = device or IotPlug("192.168.1.100", protocol=protocol)
        controller = KasaController("192.168.1.100", plug_index=plug_index)
        self._patches = [
            patch(
                "kasa.Discover.discover_single",
                new_callable=AsyncMock,
                return_value=discovered,
            ),
            patch.object(controller, "_load_credentials", return_value=None),
            patch("labctl.power.kasa.time.sleep"),
        ]
        self._discover = self._patches[0].start()
        for p in self._patches[1:]:
            p.start()
        return controller, protocol

    def test_strip_outlet_costs_two_requests(self):
        fixture = TestKasaReadPower._fixture()
        controller, protocol = self._controller(fixture, plug_index=3)

        reading = controller.read_power()

        assert reading.watts == 6.023
        assert len(protocol.requests) == 2
        sysinfo, realtime = protocol.requests
        assert set(sysinfo) == {"system"}
        outlet_3 = sorted(fixture["children"])[2]
        assert realtime == {
            "emeter": {"get_realtime": {}},
            "context": {"child_ids": [outlet_3]},
        }
        assert protocol.closed

    def test_outlet_out_of_range(self):
        controller, protocol = self._controller(
            TestKasaReadPower._fixture(), plug_index=7
        )

        with pytest.raises(RuntimeError, match="out of range"):
            controller.read_power()
        assert self._discover.await_count == 1  # not retried
        assert protocol.closed

    @staticmethod
    def _single_plug(feature="TIM:ENE", relay_state=1):
        """A single metering plug (KP115-like): no children; the meter and
        relay state are on the device itself."""
        return {
            "children": {},
            "root": {
                "system": {
                    "get_sysinfo": {
                        "alias": "Plug",
                        "model": "KP115(US)",
                        "feature": feature,
                        "relay_state": relay_state,
                        "mic_type": "IOT.SMARTPLUGSWITCH",
                        "mac": "00:00:00:00:00:00",
                        "deviceId": "0" * 40,
                        "err_code": 0,
                    }
                },
                "emeter": {
                    "get_realtime": {
                        "power_mw": 12500,
                        "voltage_mv": 120100,
                        "current_ma": 160,
                        "total_wh": 9,
                        "err_code": 0,
                    }
                },
            },
        }

    def test_single_plug(self):
        controller, protocol = self._controller(self._single_plug())

        reading = controller.read_power()

        assert (reading.watts, reading.volts, reading.amps) == (12.5, 120.1, 0.16)
        assert reading.outlet_on is True
        assert protocol.requests[-1] == {"emeter": {"get_realtime": {}}}

    def test_single_plug_index_above_one(self):
        controller, _ = self._controller(self._single_plug(), plug_index=2)

        with pytest.raises(RuntimeError, match="reports no outlets"):
            controller.read_power()

    def test_single_plug_without_a_meter(self):
        from labctl.power.base import MeteringNotSupportedError

        controller, protocol = self._controller(self._single_plug(feature="TIM"))

        with pytest.raises(MeteringNotSupportedError, match="KP115"):
            controller.read_power()
        assert len(protocol.requests) == 1  # the sysinfo only

    def test_meter_refusing_the_read(self):
        fixture = self._single_plug()
        fixture["root"]["emeter"]["get_realtime"] = {
            "err_code": -1,
            "err_msg": "module not support",
        }
        controller, _ = self._controller(fixture)

        with pytest.raises(RuntimeError, match="refused the meter read"):
            controller.read_power()

    def test_smart_device_reads_its_energy_module(self):
        """A non-IOT (SMART) device goes through python-kasa's update and
        Energy module."""
        from unittest.mock import AsyncMock

        from kasa import Module

        energy = types.SimpleNamespace(
            current_consumption=4.2, voltage=230.0, current=0.03
        )
        device = types.SimpleNamespace(
            alias="EP25",
            model="EP25(US)",
            children=[],
            modules={Module.Energy: energy},
            is_on=True,
            update=AsyncMock(),
            disconnect=AsyncMock(),
        )
        controller, _ = self._controller(self._single_plug(), device=device)

        reading = controller.read_power()

        assert (reading.watts, reading.volts, reading.amps) == (4.2, 230.0, 0.03)
        assert reading.outlet_on is True
        device.update.assert_awaited_once()
        device.disconnect.assert_awaited_once()

    def test_outlet_without_a_state_is_unknown(self):
        fixture = TestKasaReadPower._fixture()
        del fixture["root"]["system"]["get_sysinfo"]["children"][2]["state"]
        controller, _ = self._controller(fixture, plug_index=3)

        assert controller.read_power().outlet_on is None

    def test_meter_module_unsupported_is_not_metering(self):
        """Lists ENE, then refuses the emeter module (err_code -1): the
        outlet can't be metered, not a failed read (#102 review 4)."""
        from labctl.power.base import MeteringNotSupportedError

        fixture = self._single_plug()
        del fixture["root"]["emeter"]  # the fake answers "module not support"
        controller, _ = self._controller(fixture)

        with pytest.raises(MeteringNotSupportedError, match="module not support"):
            controller.read_power()
        assert self._discover.await_count == 1  # not retried

    def test_realtime_method_unsupported_is_not_metering(self):
        """The module answers, but get_realtime is "member not support"
        (err_code -2): not_metering too (#102 review 6)."""
        from labctl.power.base import MeteringNotSupportedError

        fixture = self._single_plug()
        fixture["root"]["emeter"] = {"get_vgain_igain": {}}
        controller, _ = self._controller(fixture)

        with pytest.raises(MeteringNotSupportedError, match="member not support"):
            controller.read_power()
        assert self._discover.await_count == 1

    def test_meter_module_refused_otherwise_reports_the_devices_message(self):
        from labctl.power.base import MeteringNotSupportedError

        fixture = self._single_plug()
        controller, protocol = self._controller(fixture)
        real_query = protocol.query

        async def query(request):
            if "emeter" in request:
                return {"emeter": {"err_code": -3, "err_msg": "busy"}}
            return await real_query(request)

        protocol.query = query

        with pytest.raises(RuntimeError, match="refused the meter read: busy") as e:
            controller.read_power()
        assert not isinstance(e.value, MeteringNotSupportedError)
        assert self._discover.await_count == 1

    def test_a_failing_disconnect_keeps_the_reads_own_error(self):
        from labctl.power.base import MeteringNotSupportedError

        fixture = self._single_plug(feature="TIM")
        controller, _ = self._controller(fixture)
        device = self._discover.return_value

        async def broken_disconnect():
            raise OSError("transport closed")

        device.disconnect = broken_disconnect

        with pytest.raises(MeteringNotSupportedError):
            controller.read_power()
        assert self._discover.await_count == 1

    def test_malformed_sysinfo_fails_without_retrying(self):
        fixture = self._single_plug()
        fixture["root"]["system"] = {"get_sysinfo": "nonsense"}
        controller, _ = self._controller(fixture)

        with pytest.raises(RuntimeError, match="returned no sysinfo"):
            controller.read_power()
        assert self._discover.await_count == 1

    def test_outlet_without_an_id_fails_without_retrying(self):
        fixture = TestKasaReadPower._fixture()
        del fixture["root"]["system"]["get_sysinfo"]["children"][2]["id"]
        controller, _ = self._controller(fixture, plug_index=3)

        with pytest.raises(RuntimeError, match="outlet without an id"):
            controller.read_power()
        assert self._discover.await_count == 1

    def test_malformed_reading_fails_without_retrying(self):
        fixture = self._single_plug()
        fixture["root"]["emeter"]["get_realtime"]["power_mw"] = "lots"
        controller, _ = self._controller(fixture)

        with pytest.raises(RuntimeError, match="malformed reading"):
            controller.read_power()
        assert self._discover.await_count == 1

    def test_read_failures_are_retried_once(self):
        """A failing read holds the strip's lock while it retries: one
        retry, not the switches' two."""
        from unittest.mock import AsyncMock

        controller, _ = self._controller(self._single_plug())
        with patch.object(controller, "_discover", AsyncMock()) as discover:
            discover.side_effect = OSError("no route to host")
            with pytest.raises(RuntimeError, match="after 2 attempts"):
                controller.read_power()
        assert discover.await_count == 2

    def test_discovery_sysinfo_is_not_reused(self):
        """The lab's HS300 lists its outlets in discovery by short ids
        ("00".."05") and refuses them in a child_ids context ("entry not
        exist", seen 2026-12-08): the read queries the sysinfo for the
        full ids, whatever discovery brought."""
        import copy

        from kasa.iot import IotStrip

        fixture = TestKasaReadPower._fixture()
        discovered = copy.deepcopy(fixture["root"]["system"])
        for child in discovered["get_sysinfo"]["children"]:
            child["id"] = child["id"][-2:]
        protocol = _FakeKasaIotProtocol(fixture)
        device = IotStrip("192.168.1.100", protocol=protocol)
        device._discovery_info = {"system": discovered}
        controller, _ = self._controller(fixture, plug_index=3, device=device)

        reading = controller.read_power()

        assert reading.watts == 6.023
        outlet_3 = sorted(fixture["children"])[2]
        assert protocol.requests[-1]["context"] == {"child_ids": [outlet_3]}
        assert len(protocol.requests) == 2
