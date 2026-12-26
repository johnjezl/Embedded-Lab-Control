"""Integration tests for Flask web interface and REST API."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from labctl.core import audit
from labctl.core.config import Config, Ser2NetConfig, SerialConfig
from labctl.core.manager import get_manager
from labctl.core.models import PlugType, PortType
from labctl.power import PowerState
from labctl.web.app import create_app


@pytest.fixture
def app(tmp_path):
    """Create Flask app with test configuration."""
    db_path = tmp_path / "test.db"
    config = Config(
        database_path=db_path,
        serial=SerialConfig(
            dev_dir=Path("/dev/lab"),
            base_tcp_port=4000,
            default_baud=115200,
        ),
        ser2net=Ser2NetConfig(
            config_file=tmp_path / "ser2net.yaml",
            enabled=True,
        ),
    )
    app = create_app(config)
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(app):
    """Create test client."""
    return app.test_client()


@pytest.fixture
def manager(app):
    """Get resource manager for test database."""
    with app.app_context():
        config = app.config["LABCTL_CONFIG"]
        return get_manager(config.database_path)


@pytest.fixture
def sample_sbc(manager):
    """Create a sample SBC for testing."""
    return manager.create_sbc(
        name="test-pi",
        project="test-project",
        description="Test Raspberry Pi",
        ssh_user="pi",
    )


class TestAppFactory:
    """Tests for Flask application factory."""

    def test_create_app(self, app):
        """Test app is created successfully."""
        assert app is not None
        assert app.config["TESTING"] is True

    def test_app_has_blueprints(self, app):
        """Test app has required blueprints registered."""
        assert "api" in app.blueprints
        assert "views" in app.blueprints

    def test_config_loaded(self, app):
        """Test configuration is loaded."""
        assert "LABCTL_CONFIG" in app.config
        assert app.config["LABCTL_CONFIG"].serial.dev_dir == Path("/dev/lab")

    def test_secret_key_random_when_not_configured(self, tmp_path):
        """With auth off and no key, the session key must not be a constant.

        The signed session carries the CSRF token, so a known key would let
        anyone forge one. Previously this fell back to "labctl-dev-key".
        """
        a = create_app(Config(database_path=tmp_path / "a.db"))
        b = create_app(Config(database_path=tmp_path / "b.db"))
        assert a.config["SECRET_KEY"] != "labctl-dev-key"
        assert len(a.config["SECRET_KEY"]) >= 32
        assert a.config["SECRET_KEY"] != b.config["SECRET_KEY"]

    def test_secret_key_from_config_is_used(self, tmp_path):
        config = Config(database_path=tmp_path / "c.db")
        config.auth.secret_key = "configured-key-for-test"
        assert create_app(config).config["SECRET_KEY"] == "configured-key-for-test"


class TestHealthEndpoints:
    """Tests for health check endpoints."""

    def test_health_check(self, client):
        """Test /api/health endpoint."""
        response = client.get("/api/health")
        assert response.status_code == 200

        from labctl import __version__

        data = json.loads(response.data)
        assert data["status"] == "healthy"
        assert data["version"] == __version__

    def test_status_empty(self, client):
        """Test /api/status with no SBCs."""
        response = client.get("/api/status")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["sbcs"] == []
        assert data["count"] == 0


class TestActivityEndpoints:
    """Tests for activity stream web/API surfaces."""

    def test_activity_api_lists_events(self, client, manager):
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="activity-api-sbc", project="proj")

        response = client.get("/api/activity")
        assert response.status_code == 200

        data = response.get_json()
        assert data["count"] >= 1
        assert any(
            evt["action"] == "create"
            and evt["entity_name"] == "activity-api-sbc"
            and evt["actor"] == "cli:alice"
            for evt in data["events"]
        )

    def test_activity_api_filters_by_actor(self, client, manager):
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="alice-activity-sbc", project="proj")
        with audit.activity_context("cli:bob", "cli"):
            manager.create_sbc(name="bob-activity-sbc", project="proj")

        response = client.get("/api/activity?actor=cli:alice")
        assert response.status_code == 200

        data = response.get_json()
        names = [evt["entity_name"] for evt in data["events"]]
        assert "alice-activity-sbc" in names
        assert "bob-activity-sbc" not in names

    def test_activity_api_filters_by_agent(self, client, manager):
        with audit.activity_context("mcp-stdio:1-2", "mcp", agent="fw-bot"):
            manager.create_sbc(name="bot-activity-sbc", project="proj")
        with audit.activity_context("cli:bob", "cli"):
            manager.create_sbc(name="bob-activity-sbc", project="proj")

        data = client.get("/api/activity?agent=fw-bot").get_json()
        assert [(e["entity_name"], e["agent"]) for e in data["events"]] == [
            ("bot-activity-sbc", "fw-bot")
        ]

    def test_activity_api_bad_since_is_400(self, client):
        resp = client.get("/api/activity?since=last-tuesday")
        assert resp.status_code == 400
        assert "not a timestamp" in resp.get_json()["error"]

    def test_activity_page_escapes_event_text(self, client, manager):
        """Agent names, claim reasons and SBC names are caller-chosen; the
        page escapes every field it puts into markup (#57)."""
        page = client.get("/activity").get_data(as_text=True)
        assert "function esc(" in page
        render = page[page.index("function renderRow") :]
        render = render[: render.index("return row;")]
        assert "${event." not in render  # every field goes through esc()

    def test_activity_page_renders_initial_events(self, client, manager):
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="activity-page-sbc", project="proj")

        response = client.get("/activity")
        assert response.status_code == 200
        assert b"activity-page-sbc" in response.data
        assert b"cli:alice" in response.data

    def test_activity_stream_emits_sse_frames(self, client, manager):
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="activity-stream-sbc", project="proj")

        response = client.get("/activity/stream", buffered=False)
        assert response.status_code == 200
        assert response.mimetype == "text/event-stream"

        chunks = []
        for chunk in response.response:
            chunks.append(chunk.decode())
            if "activity-stream-sbc" in chunks[-1]:
                break

        body = "".join(chunks)
        assert "retry: 2000" in body
        assert "event: activity" in body
        assert "activity-stream-sbc" in body


class TestSBCEndpoints:
    """Tests for SBC CRUD endpoints."""

    def test_list_sbcs_empty(self, client):
        """Test listing SBCs when none exist."""
        response = client.get("/api/sbcs")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["sbcs"] == []
        assert data["count"] == 0

    def test_create_sbc(self, client):
        """Test creating an SBC via API."""
        response = client.post(
            "/api/sbcs",
            data=json.dumps(
                {
                    "name": "api-test-sbc",
                    "project": "api-test",
                    "description": "Created via API",
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 201

        data = json.loads(response.data)
        assert data["name"] == "api-test-sbc"
        assert data["project"] == "api-test"
        assert data["description"] == "Created via API"

    def test_create_sbc_records_api_anonymous_actor(self, client, manager):
        """Default auth-disabled API writes should still carry attribution."""
        response = client.post(
            "/api/sbcs",
            data=json.dumps({"name": "anon-api-sbc"}),
            content_type="application/json",
        )
        assert response.status_code == 201

        row = manager.db.execute_one(
            "SELECT actor, source FROM audit_log "
            "WHERE action = 'create' AND entity_name = ?",
            ("anon-api-sbc",),
        )
        assert row["actor"] == "api:anonymous"
        assert row["source"] == "api"

    def test_create_sbc_missing_name(self, client):
        """Test creating SBC without name fails."""
        response = client.post(
            "/api/sbcs",
            data=json.dumps({"project": "test"}),
            content_type="application/json",
        )
        assert response.status_code == 400

        data = json.loads(response.data)
        assert "error" in data
        assert "name" in data["error"]

    def test_create_sbc_duplicate_name(self, client, sample_sbc):
        """Test creating SBC with duplicate name fails."""
        response = client.post(
            "/api/sbcs",
            data=json.dumps({"name": "test-pi"}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_get_sbc(self, client, sample_sbc):
        """Test getting SBC by name."""
        response = client.get("/api/sbcs/test-pi")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["name"] == "test-pi"
        assert data["project"] == "test-project"
        assert data["ssh_user"] == "pi"

    def test_get_sbc_not_found(self, client):
        """Test getting non-existent SBC returns 404."""
        response = client.get("/api/sbcs/nonexistent")
        assert response.status_code == 404

        data = json.loads(response.data)
        assert "error" in data

    def test_update_sbc(self, client, sample_sbc):
        """Test updating an SBC."""
        response = client.put(
            "/api/sbcs/test-pi",
            data=json.dumps(
                {
                    "project": "updated-project",
                    "description": "Updated description",
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["project"] == "updated-project"
        assert data["description"] == "Updated description"

    def test_update_sbc_status(self, client, sample_sbc):
        """Test updating SBC status."""
        response = client.put(
            "/api/sbcs/test-pi",
            data=json.dumps({"status": "online"}),
            content_type="application/json",
        )
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["status"] == "online"

    def test_update_sbc_invalid_status(self, client, sample_sbc):
        """Test updating with invalid status fails."""
        response = client.put(
            "/api/sbcs/test-pi",
            data=json.dumps({"status": "invalid-status"}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_delete_sbc(self, client, sample_sbc):
        """Test deleting an SBC."""
        response = client.delete("/api/sbcs/test-pi")
        assert response.status_code == 200

        # Verify it's gone
        response = client.get("/api/sbcs/test-pi")
        assert response.status_code == 404

    def test_delete_sbc_not_found(self, client):
        """Test deleting non-existent SBC returns 404."""
        response = client.delete("/api/sbcs/nonexistent")
        assert response.status_code == 404

    def test_list_sbcs_with_filter(self, client, manager):
        """Test listing SBCs with project filter."""
        manager.create_sbc(name="sbc1", project="proj-a")
        manager.create_sbc(name="sbc2", project="proj-b")
        manager.create_sbc(name="sbc3", project="proj-a")

        response = client.get("/api/sbcs?project=proj-a")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["count"] == 2
        assert all(s["project"] == "proj-a" for s in data["sbcs"])


class TestPortEndpoints:
    """Tests for serial port endpoints."""

    def test_list_ports_empty(self, client):
        """Test listing ports when none assigned."""
        response = client.get("/api/ports")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["ports"] == []
        assert data["count"] == 0

    def test_list_ports_with_assignments(self, client, manager, sample_sbc):
        """Test listing ports with assignments."""
        manager.assign_serial_port(
            sbc_id=sample_sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/test-pi",
            tcp_port=4000,
        )

        response = client.get("/api/ports")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["count"] == 1
        assert data["ports"][0]["sbc_name"] == "test-pi"
        assert data["ports"][0]["device"] == "/dev/lab/test-pi"


class TestWebAuditAttribution:
    """Audit attribution for auth-disabled browser flows."""

    def test_web_post_records_web_anonymous_actor(self, client, manager):
        sbc = manager.create_sbc(name="anon-web-sbc")

        response = client.post(
            f"/sbc/{sbc.name}/edit",
            data={
                "name": sbc.name,
                "project": "updated-project",
                "description": "",
                "ssh_user": "root",
                "status": "",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302

        row = manager.db.execute_one(
            "SELECT actor, source FROM audit_log "
            "WHERE action = 'update' AND entity_name = ?",
            (sbc.name,),
        )
        assert row["actor"] == "web:anonymous"
        assert row["source"] == "web"

    def test_assign_port_via_api(self, client, sample_sbc):
        """Test assigning port via API."""
        response = client.post(
            "/api/sbcs/test-pi/ports",
            data=json.dumps(
                {
                    "type": "console",
                    "device": "/dev/lab/new-device",
                    "baud_rate": 9600,
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 201

        data = json.loads(response.data)
        assert data["type"] == "console"
        assert data["device"] == "/dev/lab/new-device"
        assert data["baud_rate"] == 9600

    def test_assign_port_auto_tcp_uses_base_tcp_port(self, app, client, sample_sbc):
        """serial.base_tcp_port sets where auto-assignment starts."""
        app.config["LABCTL_CONFIG"].serial.base_tcp_port = 6200
        response = client.post(
            "/api/sbcs/test-pi/ports",
            data=json.dumps({"type": "console", "device": "/dev/lab/new-device"}),
            content_type="application/json",
        )
        assert response.status_code == 201
        assert json.loads(response.data)["tcp_port"] == 6200

    def test_assign_port_invalid_type(self, client, sample_sbc):
        """Test assigning port with invalid type fails."""
        response = client.post(
            "/api/sbcs/test-pi/ports",
            data=json.dumps(
                {
                    "type": "invalid-type",
                    "device": "/dev/lab/test",
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 400


class TestPowerEndpoints:
    """Tests for power control endpoints."""

    def test_get_power_no_plug(self, client, sample_sbc):
        """Test getting power status with no plug assigned."""
        response = client.get("/api/sbcs/test-pi/power")
        assert response.status_code == 400

        data = json.loads(response.data)
        assert "No power plug" in data["error"]

    def test_power_action_no_plug(self, client, sample_sbc):
        """Test power action with no plug assigned."""
        response = client.post(
            "/api/sbcs/test-pi/power",
            data=json.dumps({"action": "on"}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_power_action_missing_action(self, client, manager, sample_sbc):
        """Test power action without action field fails."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        response = client.post(
            "/api/sbcs/test-pi/power",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert response.status_code == 400

        data = json.loads(response.data)
        assert "action is required" in data["error"]

    @pytest.mark.parametrize(
        "body", [{"action": 1}, {"action": None}, {"action": ["on"]}, ["action"], "on"]
    )
    def test_power_action_non_string_action(self, client, manager, sample_sbc, body):
        """A non-string action, or a body that isn't an object, is a 400."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        response = client.post(
            "/api/sbcs/test-pi/power",
            data=json.dumps(body),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "action is required" in json.loads(response.data)["error"]

    @patch("labctl.power.board.PowerController")
    def test_power_outcome_unknown(self, mock_power, client, manager, sample_sbc):
        """#104: a switch that timed out after it was sent isn't reported
        as a plain failure."""
        from labctl.power import PowerOutcomeUnknownError, PowerState

        manager.assign_power_plug(
            sample_sbc.id, plug_type=PlugType.KASA, address="192.0.2.10"
        )
        mock_power.from_plug.return_value.power_off.side_effect = (
            PowerOutcomeUnknownError("timed out", PowerState.ON)
        )
        response = client.post("/api/sbcs/test-pi/power", json={"action": "off"})

        assert response.status_code == 500
        assert response.get_json() == {
            "error": "timed out",
            "outcome": "unknown",
            "state": "on",
        }

    @patch("labctl.power.board.PowerController")
    def test_power_on_worked_but_state_unreadable(
        self, mock_power, client, manager, sample_sbc
    ):
        """#104: a failed read after a switch that worked isn't an error."""
        manager.assign_power_plug(
            sample_sbc.id, plug_type=PlugType.KASA, address="192.0.2.10"
        )
        mock_power.from_plug.return_value.power_on.return_value = True
        mock_power.from_plug.return_value.get_state.side_effect = RuntimeError("slow")
        response = client.post("/api/sbcs/test-pi/power", json={"action": "on"})

        assert response.status_code == 200
        assert response.get_json()["success"] is True
        assert response.get_json()["state"] == "unknown"

    def test_power_action_invalid_action(self, client, manager, sample_sbc):
        """Test power action with invalid action fails."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        response = client.post(
            "/api/sbcs/test-pi/power",
            data=json.dumps({"action": "invalid"}),
            content_type="application/json",
        )
        assert response.status_code == 400

        data = json.loads(response.data)
        assert "must be on, off, or cycle" in data["error"]

    @patch("labctl.power.board.PowerController")
    def test_power_on(self, mock_power, client, manager, sample_sbc):
        """Test power on action."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        mock_controller = MagicMock()
        mock_controller.power_on.return_value = True
        mock_controller.get_state.return_value = PowerState.ON
        mock_power.from_plug.return_value = mock_controller

        response = client.post(
            "/api/sbcs/test-pi/power",
            data=json.dumps({"action": "on"}),
            content_type="application/json",
        )
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["success"] is True
        assert data["action"] == "on"
        assert data["state"] == "on"

    @patch("labctl.power.board.PowerController")
    def test_power_off(self, mock_power, client, manager, sample_sbc):
        """Test power off action."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        mock_controller = MagicMock()
        mock_controller.power_off.return_value = True
        mock_controller.get_state.return_value = PowerState.OFF
        mock_power.from_plug.return_value = mock_controller

        response = client.post(
            "/api/sbcs/test-pi/power",
            data=json.dumps({"action": "off"}),
            content_type="application/json",
        )
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["success"] is True
        assert data["action"] == "off"

    @patch("labctl.power.board.PowerController")
    def test_power_cycle(self, mock_power, client, manager, sample_sbc):
        """Test power cycle action."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        mock_controller = MagicMock()
        mock_controller.power_off.return_value = True
        mock_controller.power_on.return_value = True
        mock_controller.get_state.return_value = PowerState.ON
        mock_power.from_plug.return_value = mock_controller

        with patch("labctl.actuators.runtime.time.sleep") as sleep:
            response = client.post(
                "/api/sbcs/test-pi/power",
                data=json.dumps({"action": "cycle", "delay": 3.0}),
                content_type="application/json",
            )
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["success"] is True
        assert data["action"] == "cycle"
        # Off, wait, on (pre_power bindings are applied before the on).
        mock_controller.power_off.assert_called_once()
        sleep.assert_called_once_with(3.0)
        mock_controller.power_on.assert_called_once()

    @patch("labctl.web.api.PowerController")
    def test_get_power_status(self, mock_power, client, manager, sample_sbc):
        """Test getting power status."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        mock_controller = MagicMock()
        mock_controller.get_state.return_value = PowerState.ON
        mock_power.from_plug.return_value = mock_controller

        response = client.get("/api/sbcs/test-pi/power")
        assert response.status_code == 200

        data = json.loads(response.data)
        assert data["state"] == "on"
        assert data["plug_type"] == "tasmota"


class TestDashboardViews:
    """Tests for dashboard HTML views."""

    def test_dashboard_empty(self, client):
        """Test dashboard with no SBCs."""
        response = client.get("/")
        assert response.status_code == 200
        assert b"Lab Controller" in response.data
        assert b"No SBCs configured" in response.data

    def test_dashboard_with_sbcs(self, client, sample_sbc):
        """Test dashboard displays SBCs."""
        response = client.get("/")
        assert response.status_code == 200
        assert b"test-pi" in response.data
        assert b"test-project" in response.data

    def test_sbc_detail_page(self, client, sample_sbc):
        """Test SBC detail page."""
        response = client.get("/sbc/test-pi")
        assert response.status_code == 200
        assert b"test-pi" in response.data
        assert b"Test Raspberry Pi" in response.data

    def test_sbc_detail_not_found(self, client):
        """Test SBC detail page for non-existent SBC redirects."""
        response = client.get("/sbc/nonexistent", follow_redirects=True)
        assert response.status_code == 200
        # Should redirect to dashboard with flash message
        assert b"not found" in response.data

    @patch("labctl.power.board.PowerController")
    def test_power_action_view(self, mock_power, client, manager, sample_sbc):
        """Test power action via view."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        mock_controller = MagicMock()
        mock_controller.power_on.return_value = True
        mock_power.from_plug.return_value = mock_controller

        response = client.post(
            "/sbc/test-pi/power/on",
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"Power ON" in response.data

    def test_power_action_no_plug_view(self, client, sample_sbc):
        """Test power action via view with no plug."""
        response = client.post(
            "/sbc/test-pi/power/on",
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"No power plug" in response.data

    def test_power_action_unknown_action(self, client, manager, sample_sbc):
        """Test power action with unknown action."""
        manager.assign_power_plug(
            sample_sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.100",
        )

        response = client.post(
            "/sbc/test-pi/power/invalid",
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"Unknown action" in response.data


# ---------------------------------------------------------------------------
# Claim REST API tests
# ---------------------------------------------------------------------------


class TestClaimApi:
    """Tests for /api/claims/* REST endpoints."""

    def test_list_claims_empty(self, client, manager, sample_sbc):
        response = client.get("/api/claims")
        assert response.status_code == 200
        data = response.get_json()
        assert data["count"] == 0

    def test_claim_and_get(self, client, manager, sample_sbc):
        # Create a claim via the API
        response = client.post(
            f"/api/claims/{sample_sbc.name}",
            json={"duration_minutes": 10, "reason": "web test"},
        )
        assert response.status_code == 201
        data = response.get_json()
        assert data["status"] == "claimed"

        # Verify via GET
        response = client.get(f"/api/claims/{sample_sbc.name}")
        assert response.status_code == 200
        data = response.get_json()
        assert data["claimed"] is True

    def test_claim_conflict(self, client, manager, sample_sbc):
        # Create claim via manager (different session)
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        response = client.post(
            f"/api/claims/{sample_sbc.name}",
            json={"reason": "web attempt"},
        )
        assert response.status_code == 409
        data = response.get_json()
        assert data["error"] == "sbc_claimed"

    def test_force_release(self, client, manager, sample_sbc):
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        response = client.post(
            f"/api/claims/{sample_sbc.name}/force-release",
            json={"reason": "emergency"},
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data["status"] == "force_released"
        assert manager.get_active_claim(sample_sbc.name) is None

    def test_request_release(self, client, manager, sample_sbc):
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="holder",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="work",
        )
        response = client.post(
            f"/api/claims/{sample_sbc.name}/request-release",
            json={"reason": "need it"},
        )
        assert response.status_code == 200
        claim = manager.get_active_claim(sample_sbc.name)
        assert len(claim.pending_requests) == 1

    def test_claim_history(self, client, manager, sample_sbc):
        # Create and release a claim
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="a",
            session_id="s",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        manager.release_claim(sample_sbc.name, "s")
        response = client.get(f"/api/claims/{sample_sbc.name}/history")
        assert response.status_code == 200
        data = response.get_json()
        assert len(data["history"]) == 1

    def test_release_and_renew_own_claim_without_auth(
        self, client, manager, sample_sbc
    ):
        """Without auth, web/REST callers share one identity (an operator),
        so a claim made over REST can be renewed and released over REST."""
        response = client.post(
            f"/api/claims/{sample_sbc.name}",
            json={"duration_minutes": 10, "reason": "web test"},
        )
        assert response.status_code == 201

        response = client.post(
            f"/api/claims/{sample_sbc.name}/renew",
            json={"duration_minutes": 20},
        )
        assert response.status_code == 200
        assert response.get_json()["claim"]["duration_seconds"] == 1200

        response = client.post(f"/api/claims/{sample_sbc.name}/release")
        assert response.status_code == 200
        assert manager.get_active_claim(sample_sbc.name) is None

    def test_renew_session_claim_says_duration_not_applied(
        self, client, manager, sample_sbc
    ):
        """A session claim (#73) only takes heartbeats: REST says so rather
        than answer 'renewed' as if the new duration applied."""
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="agent",
            session_id="web:anonymous",  # the caller (no auth), as its owner
            session_kind="mcp-http",
            duration_seconds=1800,
            reason="long run",
            hold="session",
        )
        response = client.post(
            f"/api/claims/{sample_sbc.name}/renew", json={"duration_minutes": 120}
        )
        assert response.status_code == 200
        body = response.get_json()
        assert "not applied" in body["note"]
        assert body["claim"]["duration_seconds"] == 1800
        assert body["claim"]["hold"] == "session"
        # Without a duration there is nothing to explain.
        response = client.post(f"/api/claims/{sample_sbc.name}/renew", json={})
        assert "note" not in response.get_json()

    def test_release_and_renew_require_claimant(self, client, manager, sample_sbc):
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        response = client.post(f"/api/claims/{sample_sbc.name}/release")
        assert response.status_code == 403
        assert response.get_json()["error"] == "not_claimant"

        response = client.post(
            f"/api/claims/{sample_sbc.name}/renew",
            json={"duration_minutes": 20},
        )
        assert response.status_code == 403
        assert response.get_json()["error"] == "not_claimant"

    def test_claim_not_found_sbc(self, client):
        response = client.get("/api/claims/nonexistent")
        assert response.status_code == 404

    def test_list_claims_active(self, client, manager, sample_sbc):
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="web-agent",
            session_id="s1",
            session_kind="cli",
            duration_seconds=600,
            reason="testing",
        )
        response = client.get("/api/claims")
        data = response.get_json()
        assert data["count"] == 1
        assert data["claims"][0]["agent_name"] == "web-agent"


class TestDashboardClaims:
    """Tests that dashboard and SBC detail pages surface claims."""

    def test_dashboard_shows_claim_badge(self, client, manager, sample_sbc):
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="dashboard-agent",
            session_id="s1",
            session_kind="cli",
            duration_seconds=600,
            reason="visible on dashboard",
        )
        response = client.get("/")
        assert response.status_code == 200
        assert b"dashboard-agent" in response.data
        assert b"claim-badge" in response.data

    def test_session_claim_shown_as_session(self, client, manager, sample_sbc):
        """A session claim's deadline is only its heartbeat window (#73)."""
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="session-agent",
            session_id="mcp-stdio:1-1",
            session_kind="mcp-stdio",
            duration_seconds=1800,
            reason="long run",
            hold="session",
        )
        assert b'title="Held for its MCP session">session<' in client.get("/").data
        detail = client.get(f"/sbc/{sample_sbc.name}").data
        assert b"For its MCP session" in detail
        assert b"Time remaining" not in detail
        api = client.get(f"/api/claims/{sample_sbc.name}").get_json()
        assert api["claim"]["hold"] == "session"

    def test_dashboard_no_badge_when_free(self, client, manager, sample_sbc):
        response = client.get("/")
        assert response.status_code == 200
        assert b"claim-badge" not in response.data

    def test_sbc_detail_shows_claim_section(self, client, manager, sample_sbc):
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="detail-agent",
            session_id="s1",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="bringup testing",
        )
        response = client.get(f"/sbc/{sample_sbc.name}")
        assert response.status_code == 200
        assert b"detail-agent" in response.data
        assert b"bringup testing" in response.data
        assert b"Active Claim" in response.data

    def test_sbc_detail_no_claim_section_when_free(self, client, manager, sample_sbc):
        response = client.get(f"/sbc/{sample_sbc.name}")
        assert response.status_code == 200
        assert b"Active Claim" not in response.data

    def test_force_release_button_redirects(self, client, manager, sample_sbc):
        """Force-release via dashboard redirects back to SBC detail."""
        manager.claim_sbc(
            sbc_name=sample_sbc.name,
            agent_name="holder",
            session_id="s1",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        response = client.post(
            f"/sbc/{sample_sbc.name}/claim/force-release",
            data={"reason": "dashboard override"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        # Should have redirected to SBC detail and shown flash
        assert b"Force-released" in response.data
        assert manager.get_active_claim(sample_sbc.name) is None


class TestSettingsStatusRetention:
    """health.status_retention_days on the settings page: 0 keeps all."""

    @pytest.mark.parametrize("days,shown", [(0, "keep all"), (30, "30 days")])
    def test_shown(self, app, client, days, shown):
        app.config["LABCTL_CONFIG"].health.status_retention_days = days
        response = client.get("/settings")
        assert response.status_code == 200
        text = response.data.decode()
        row = text[text.index("Status Retention") :][:120]
        assert shown in row
        if days == 0:
            assert "0 days" not in row


class _FakeMeteringPlug:
    """A metering controller with one fixed reading (or ``error``)."""

    def __init__(self, error=None):
        from datetime import datetime, timezone

        from labctl.power.base import PowerReading

        self.error = error
        self.reading = PowerReading(
            watts=6.023,
            volts=119.627,
            amps=0.082,
            measured_at=datetime(2026, 12, 7, 6, 30, tzinfo=timezone.utc),
            outlet_on=True,
        )

    def read_power(self):
        if self.error is not None:
            raise self.error
        return self.reading


def _register_fake_metering_plug():
    from labctl.power.base import PowerMeter

    PowerMeter.register(_FakeMeteringPlug)


_register_fake_metering_plug()


class TestPowerReadingEndpoint:
    """GET /api/sbcs/<name>/power/reading (#94)."""

    def _get(self, client, plug, name="test-pi"):
        with patch("labctl.power.base.PowerController.from_plug", return_value=plug):
            response = client.get(f"/api/sbcs/{name}/power/reading")
        return response, json.loads(response.data)

    def _with_plug(self, manager, sbc):
        manager.assign_power_plug(
            sbc.id, plug_type=PlugType.KASA, address="192.168.4.140", plug_index=3
        )

    def test_returns_the_reading(self, client, manager, sample_sbc):
        self._with_plug(manager, sample_sbc)

        response, data = self._get(client, _FakeMeteringPlug())

        assert response.status_code == 200
        assert data["watts"] == 6.023
        assert data["volts"] == 119.627
        assert data["amps"] == 0.082
        assert data["measured_at"] == "2026-12-07T06:30:00.000000Z"
        assert data["server_time"].endswith("Z")
        assert data["plug"] == {"type": "kasa", "address": "192.168.4.140", "index": 3}

    def test_unknown_board(self, client):
        response, data = self._get(client, _FakeMeteringPlug(), name="nope")

        assert response.status_code == 404
        assert data["code"] == "sbc_not_found"
        assert data["sbc_name"] == "nope"

    def test_board_without_a_plug(self, client, sample_sbc):
        response, data = self._get(client, _FakeMeteringPlug())

        assert response.status_code == 400
        assert data["code"] == "no_power_plug"
        assert data["sbc_name"] == "test-pi"
        assert "No power plug" in data["error"]

    def test_plug_without_a_meter(self, client, manager, sample_sbc):
        from labctl.power.base import MeteringNotSupportedError

        self._with_plug(manager, sample_sbc)
        plug = _FakeMeteringPlug(error=MeteringNotSupportedError("no energy meter"))

        response, data = self._get(client, plug)

        assert response.status_code == 409
        assert data["code"] == "not_metering"
        assert "no energy meter" in data["error"]

    def test_plug_type_without_metering(self, client, manager, sample_sbc):
        from labctl.power.tasmota import TasmotaController

        self._with_plug(manager, sample_sbc)

        response, data = self._get(client, TasmotaController("192.168.4.140"))

        assert response.status_code == 409
        assert data["code"] == "not_metering"

    def test_read_failure(self, client, manager, sample_sbc):
        self._with_plug(manager, sample_sbc)
        plug = _FakeMeteringPlug(error=RuntimeError("no answer after 3 attempts"))

        response, data = self._get(client, plug)

        assert response.status_code == 502
        assert data["code"] == "read_failed"

    def test_missing_extra(self, client, manager, sample_sbc):
        from labctl.extras import MissingExtraError

        self._with_plug(manager, sample_sbc)
        plug = _FakeMeteringPlug(error=MissingExtraError("kasa"))

        response, data = self._get(client, plug)

        assert response.status_code == 500
        assert data["code"] == "missing_extra"

    def test_unexpected_failure_is_json(self, client, manager, sample_sbc):
        self._with_plug(manager, sample_sbc)
        plug = _FakeMeteringPlug(error=KeyError("system"))

        response, data = self._get(client, plug)

        assert response.status_code == 500
        assert data["code"] == "internal_error"

    def test_unknown_plug_type(self, client, manager, sample_sbc):
        self._with_plug(manager, sample_sbc)
        with patch(
            "labctl.power.base.PowerController.from_plug",
            side_effect=ValueError("Unsupported plug type: zigbee"),
        ):
            response = client.get("/api/sbcs/test-pi/power/reading")
        data = json.loads(response.data)

        assert response.status_code == 409
        assert data["code"] == "not_metering"
        assert "zigbee" in data["error"]


def _store_readings(manager, name, offsets, watts=6.0):
    """Readings of ``name`` at ``offsets`` seconds from now."""
    from datetime import timedelta

    from labctl.core import timeutil
    from labctl.power.base import PowerReading
    from labctl.power.samples import insert_samples

    sbc_id = manager.get_sbc_by_name(name).id
    now = timeutil.now()
    insert_samples(
        manager.db,
        [
            (sbc_id, PowerReading(watts, 120.0, 0.05, now + timedelta(seconds=s)))
            for s in offsets
        ],
    )


def _hour_ago():
    from datetime import timedelta

    from labctl.core import timeutil

    return timeutil.iso(timeutil.now() - timedelta(hours=1))


def _heartbeat(manager, boards=None):
    from labctl.core import timeutil
    from labctl.power.samples import write_heartbeat

    write_heartbeat(manager.db, timeutil.now(), {"boards": boards or {}})


@pytest.fixture
def plugged_sbc(manager, sample_sbc):
    manager.assign_power_plug(
        sample_sbc.id, plug_type=PlugType.KASA, address="192.168.4.140", plug_index=3
    )
    return manager.get_sbc_by_name(sample_sbc.name)


class TestPowerSamplingEndpoints:
    """GET /api/sbcs/<name>/power/samples, POST .../power/watch and GET
    /api/power/latest (#94 part 3). None of them reads a plug."""

    @pytest.fixture(autouse=True)
    def no_plug_reads(self):
        with patch(
            "labctl.power.base.PowerController.from_plug",
            side_effect=AssertionError("a plug was read"),
        ):
            yield

    def test_samples(self, client, manager, plugged_sbc, clock):
        # The clock is stopped: the window ends when the endpoint handles the
        # request, so on a running clock its energy grows with any delay (#117).
        from datetime import timedelta

        from labctl.core import timeutil

        _store_readings(manager, "test-pi", range(-12, 60))
        _heartbeat(manager)
        since = timeutil.iso(timeutil.now() - timedelta(seconds=10))

        response = client.get(
            "/api/sbcs/test-pi/power/samples",
            query_string={"since": since, "include_samples": "true", "max_samples": 4},
        )
        data = json.loads(response.data)

        assert response.status_code == 200, data
        assert data["window_seconds"] == 10.0
        assert data["energy_joules"] == 60.0
        assert data["coverage"] == 1.0
        assert len(data["samples"]) == 4
        assert data["server_time"].endswith("Z")

    @pytest.mark.parametrize(
        "name,query,status,code",
        [
            ("nope", {"since": "2026-12-01T00:00:00Z"}, 404, "sbc_not_found"),
            ("test-pi", {}, 400, "invalid_window"),
            ("test-pi", {"since": "never"}, 400, "invalid_window"),
            ("test-pi", {"since": "1h", "max_samples": "x"}, 400, "invalid_window"),
            ("test-pi", {"since": "1h", "max_samples": "0"}, 400, "invalid_window"),
        ],
    )
    def test_samples_errors(
        self, client, manager, plugged_sbc, name, query, status, code
    ):
        response = client.get(f"/api/sbcs/{name}/power/samples", query_string=query)
        data = json.loads(response.data)

        assert response.status_code == status
        assert data["code"] == code
        assert data["sbc_name"] == name
        assert isinstance(data["error"], str)  # the REST convention: the message

    def test_samples_without_a_poller(self, client, manager, plugged_sbc):
        response = client.get(
            "/api/sbcs/test-pi/power/samples",
            query_string={"since": _hour_ago()},
        )

        assert response.status_code == 503
        assert json.loads(response.data)["code"] == "no_poller"

    def test_samples_no_plug(self, client, sample_sbc):
        response = client.get(
            "/api/sbcs/test-pi/power/samples",
            query_string={"since": _hour_ago()},
        )

        assert response.status_code == 400
        assert json.loads(response.data)["code"] == "no_power_plug"

    def test_watch_and_stop(self, client, manager, plugged_sbc):
        from labctl.power.samples import watch_ends

        _heartbeat(manager)

        response = client.post("/api/sbcs/test-pi/power/watch", json={"minutes": 5})
        data = json.loads(response.data)

        assert response.status_code == 200, data
        assert data["watching"] is True and data["watch_hz"] == 3.0
        assert "warning" not in data
        assert watch_ends(manager.db, plugged_sbc.id) is not None
        row = manager.db.execute_one(
            "SELECT actor FROM audit_log WHERE action = 'power_watch'"
        )
        assert row["actor"].startswith("api:")

        response = client.post("/api/sbcs/test-pi/power/watch", json={"minutes": 0})
        data = json.loads(response.data)

        assert data["watching"] is False and data["stopped"] == 1
        assert watch_ends(manager.db, plugged_sbc.id) is None

    def test_watch_defaults_to_ten_minutes(self, client, manager, plugged_sbc):
        from labctl.core import timeutil

        response = client.post("/api/sbcs/test-pi/power/watch")
        data = json.loads(response.data)

        left = timeutil.from_db(data["until"]) - timeutil.now()
        assert 9 * 60 < left.total_seconds() <= 10 * 60
        assert "no power poller running" in data["warning"]

    @pytest.mark.parametrize("minutes", [-1, "ten", True, None])
    def test_watch_rejects_bad_minutes(self, client, plugged_sbc, minutes):
        response = client.post(
            "/api/sbcs/test-pi/power/watch", json={"minutes": minutes}
        )

        assert response.status_code == 400
        assert json.loads(response.data)["code"] == "invalid_window"

    def test_watch_unknown_board(self, client):
        response = client.post("/api/sbcs/nope/power/watch", json={"minutes": 1})

        assert response.status_code == 404
        assert json.loads(response.data)["code"] == "sbc_not_found"

    def test_latest(self, client, manager, plugged_sbc):
        manager.create_sbc(name="bare")
        _store_readings(manager, "test-pi", [-1], watts=4.25)
        _heartbeat(manager, {"test-pi": {"state": "sampling"}})

        data = json.loads(client.get("/api/power/latest").data)

        assert data["poller"]["running"] is True
        assert list(data["boards"]) == ["test-pi"]
        assert data["boards"]["test-pi"]["watts"] == 4.25

    def test_latest_failure_is_json(self, client):
        with patch(
            "labctl.power.samples.latest_power",
            side_effect=RuntimeError("database is locked"),
        ):
            response = client.get("/api/power/latest")

        assert response.status_code == 500
        assert json.loads(response.data) == {
            "error": "database is locked",
            "code": "internal_error",
        }

    def test_internal_errors_are_logged(self, client, plugged_sbc, caplog):
        with patch("labctl.power.samples.sbc_window", side_effect=RuntimeError("bug")):
            response = client.get(
                "/api/sbcs/test-pi/power/samples",
                query_string={"since": _hour_ago()},
            )

        assert json.loads(response.data)["code"] == "internal_error"
        assert any(
            r.exc_info and "power route" in r.getMessage() for r in caplog.records
        )

    def test_expected_errors_are_not_logged_as_faults(
        self, client, plugged_sbc, caplog
    ):
        response = client.get(
            "/api/sbcs/test-pi/power/samples", query_string={"since": "never"}
        )

        assert json.loads(response.data)["code"] == "invalid_window"
        assert not any("power route" in r.getMessage() for r in caplog.records)


class TestDashboardWatts:
    """The dashboard's watts, from the stored readings (#94 part 3)."""

    @pytest.fixture(autouse=True)
    def plug_state(self):
        # The dashboard still asks the plug for on/off (as before); the
        # watts must come from the database.
        controller = MagicMock()
        controller.get_state.return_value = PowerState.ON
        with patch("labctl.web.views.PowerController") as cls:
            cls.from_plug.return_value = controller
            yield

    def test_dashboard_shows_watts(self, client, manager, plugged_sbc):
        _store_readings(manager, "test-pi", [-1], watts=6.5)
        _heartbeat(manager)

        html = client.get("/").data.decode()

        assert 'data-power-watts="test-pi"' in html
        assert "6.50 W" in html
        assert "startPowerRefresh(" in html

    def test_detail_page_shows_watts(self, client, manager, plugged_sbc):
        _store_readings(manager, "test-pi", [-1], watts=6.5)
        _heartbeat(manager)

        html = client.get("/sbc/test-pi").data.decode()

        assert "6.50 W" in html

    def test_detail_page_keeps_an_empty_power_row_for_the_refresh(
        self, client, manager, plugged_sbc
    ):
        _heartbeat(manager, {"test-pi": {"state": "not_metering"}})

        html = client.get("/sbc/test-pi").data.decode()

        assert "<tr data-power-row hidden>" in html
        assert 'data-power-watts="test-pi"' in html

    def test_refresh_json(self, client, manager, plugged_sbc):
        from labctl.power.samples import add_watch

        _store_readings(manager, "test-pi", [-1], watts=6.5)
        add_watch(manager.db, plugged_sbc.id, 5, "test")
        _heartbeat(manager)

        data = json.loads(client.get("/power/latest.json").data)

        label = data["boards"]["test-pi"]
        assert label["text"] == "6.50 W"
        assert label["watched"] is True
        assert "watched" in label["title"]

    def test_no_poller(self, client, manager, plugged_sbc):
        data = json.loads(client.get("/power/latest.json").data)

        label = data["boards"]["test-pi"]
        assert label["text"] == "– W"
        assert "No power poller running" in label["title"]

    def test_a_failed_refresh_is_an_error_not_no_boards(self, client, plugged_sbc):
        # A 200 with no boards would clear every cell; a 500 marks them stale.
        with patch(
            "labctl.power.samples.latest_power", side_effect=RuntimeError("locked")
        ):
            response = client.get("/power/latest.json")

        assert response.status_code == 500
        assert json.loads(response.data) == {"error": "locked"}

    def test_a_broken_database_read_still_renders(self, client, plugged_sbc):
        with patch(
            "labctl.power.samples.latest_power", side_effect=RuntimeError("boom")
        ):
            response = client.get("/")

        assert response.status_code == 200
        assert b"test-pi" in response.data


class TestPowerLabel:
    """power_label: the dashboard's watts text and tooltip."""

    def label(self, poller_running=True, **entry):
        from labctl.web.views import power_label

        return power_label(entry, poller_running)

    def test_fresh_reading(self):
        got = self.label(watts=3.254, age_seconds=1.2, state="sampling")
        assert got == {
            "text": "3.25 W",
            "title": "At the wall, 1.2 s ago",
            "watched": False,
        }

    def test_watched(self):
        got = self.label(watts=3.0, age_seconds=0.3, watched=True)
        assert got["watched"] is True and "watched" in got["title"]

    def test_not_metering_shows_nothing(self):
        assert self.label(state="not_metering")["text"] == ""

    def test_stale_reading(self):
        got = self.label(measured_at="x", age_seconds=42.0, state="error")
        assert got == {"text": "– W", "title": "No reading for 42 s (poller: error)"}

    def test_no_reading_yet(self):
        assert (
            self.label(state="sampling")["title"] == "No reading in the last 10 minutes"
        )

    def test_no_poller(self):
        got = self.label(poller_running=False, measured_at="x", age_seconds=99)
        assert "No power poller running" in got["title"]
