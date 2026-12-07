"""Device custody (#84) on MCP, CLI and REST for history from before the
upgrade (a v15 database), force-released and SD card switch rows, and
an old REST client's form release."""

import json
import sqlite3
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core import audit, timeutil
from labctl.core.config import load_config
from labctl.core.manager import get_manager
from labctl.core.models import cli_session_id
from labctl.web.app import create_app
from tests.unit.test_database import _v15_database

pytest.importorskip("mcp")


def _cfg(tmp_path, db):
    p = tmp_path / "config.yaml"
    p.write_text(f"database_path: {db}\n")
    return p


def _mcp_get(config_path, manager, sbc, **kw):
    from labctl import mcp_server

    with (
        patch.object(mcp_server, "_get_manager", return_value=manager),
        patch.object(mcp_server, "_get_config", return_value=load_config(config_path)),
    ):
        return json.loads(mcp_server.get_custody(sbc, **kw))


def _cli_get(config_path, sbc, custody_id):
    r = CliRunner().invoke(
        main,
        ["-c", str(config_path), "custody", sbc, "--json", "--custody-id", custody_id],
    )
    assert r.exit_code == 0, r.output
    return json.loads(r.output)


def _rest_get(config_path, sbc, custody_id):
    app = create_app(load_config(config_path))
    app.config["TESTING"] = True
    resp = app.test_client().get(
        f"/api/claims/{sbc}/custody", query_string={"custody_id": custody_id}
    )
    assert resp.status_code == 200, resp.data
    return resp.get_json()


class TestV15MigrationThroughSurfaces:
    def test_v15_history_seen_alike_everywhere(self, tmp_path):
        db = _v15_database(tmp_path / "v15.db")
        now = timeutil.now()
        c = sqlite3.connect(db)
        c.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        c.execute("INSERT INTO sbcs (name) VALUES ('pj')")
        rows = [
            ("john", "cli-john@lab", "cli", None, "released", 30),
            ("al", "mcp-http:1-1:alice", "mcp-http", "alice", "expired", 25),
            ("bob", "web:bob", "web", "bob", "force-released", 20),
            ("st", "mcp-stdio:5-5", "mcp-stdio", None, "session-lost", 15),
        ]
        for agent, sess, kind, owner, why, h in rows:
            t = now - timedelta(hours=h)
            c.execute(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " owner, reason, duration_seconds, acquired_at, expires_at,"
                " released_at, release_reason, released_by) VALUES"
                " (1, ?, ?, ?, ?, 'r', 600, ?, ?, ?, ?, 'x')",
                (
                    agent,
                    sess,
                    kind,
                    owner,
                    timeutil.to_db(t),
                    timeutil.to_db(t + timedelta(minutes=10)),
                    timeutil.to_db_s(t + timedelta(minutes=5)),
                    why,
                ),
            )
        # An action outside any claim, one under bob's claim, one on pj.
        for actor, h, sbc_id, name in (
            ("web:carol", 10, 1, "pi"),
            ("api:bob", 20 - 0.05, 1, "pi"),
            ("web:carol", 9, 2, "pj"),
        ):
            c.execute(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source, result)"
                " VALUES ('power_cycle', 'sbc', ?, ?, ?, ?, 'web', 'ok')",
                (sbc_id, name, timeutil.to_db_ms(now - timedelta(hours=h)), actor),
            )
        c.commit()
        c.close()
        cfg = _cfg(tmp_path, db)
        manager = get_manager(db)
        # John's identity after the upgrade is cli:john; his old release
        # is the baseline.
        a = _mcp_get(cfg, manager, "pi", custody_id="cli:john")
        b = _cli_get(cfg, "pi", "cli:john")
        r = _rest_get(cfg, "pi", "cli:john")
        assert a == b == r
        assert a["baseline"] is not None and a["history_complete"] is True
        ids = [h["custody_id"] for h in a["holders_since"]]
        assert ids == ["mcp-stdio:5-5", "api:bob", "mcp-http:1-1:alice"]
        notes = [h.get("note") for h in a["holders_since"]]
        assert notes == [
            "ended without a statement (session-lost); state unknown",
            "ended without a statement (force-released); state unknown",
            "ended without a statement (expired); state unknown",
        ]
        assert a["actions_since"] == [
            {"actor": "web:carol", "counts": {"power_cycle": 1}}
        ]
        assert "session-lost" in a["warning"]

    def test_cli_claim_after_upgrade_continues_history(self, tmp_path):
        db = _v15_database(tmp_path / "v15.db")
        now = timeutil.now()
        c = sqlite3.connect(db)
        c.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        t = now - timedelta(hours=2)
        import getpass

        user = getpass.getuser()
        c.execute(
            "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
            " reason, duration_seconds, acquired_at, expires_at, released_at,"
            " release_reason, released_by) VALUES"
            " (1, ?, ?, 'cli', 'r', 600, ?, ?, ?, 'released', 'x')",
            (
                user,
                cli_session_id(user),
                timeutil.to_db(t),
                timeutil.to_db(t + timedelta(minutes=10)),
                timeutil.to_db_s(t + timedelta(minutes=5)),
            ),
        )
        c.commit()
        c.close()
        cfg = _cfg(tmp_path, db)
        with patch("labctl.cli._cli_user", return_value=user):
            r = CliRunner().invoke(
                main, ["-c", str(cfg), "claim", "pi", "-r", "again", "-d", "10m"]
            )
        assert r.exit_code == 0, r.output
        assert "no activity recorded since your release" in r.output, r.output


class TestForceReleasedNextClaimant:
    def test_rest_and_cli(self, tmp_path):
        db = tmp_path / "f.db"
        cfg = _cfg(tmp_path, db)
        manager = get_manager(db)
        manager.create_sbc(name="pi")
        manager.claim_sbc("pi", "z", "mcp-stdio:7-7", "mcp-stdio", 600, "r")
        manager.force_release_claim("pi", "stuck")
        app = create_app(load_config(cfg))
        app.config["TESTING"] = True
        resp = app.test_client().post("/api/claims/pi", json={"reason": "x"})
        assert resp.status_code == 201, resp.data
        custody = resp.get_json()["custody"]
        assert "force-released" in custody["warning"]
        assert custody["holders_since"][0]["ended"] == "force-released"
        app.test_client().post("/api/claims/pi/release", json={})
        r = CliRunner().invoke(main, ["-c", str(cfg), "claim", "pi", "-r", "x"])
        assert r.exit_code == 0, r.output
        # The last ended claim is now api:anonymous's plain release: no
        # warning; but the force-released holder is still listed.
        assert "force-released" in r.output, r.output


class TestSdwireEchoInCustody:
    def test_switch_on_sharing_board_counted_once_before_and_after(self, tmp_path):
        from labctl.sdwire.controller import SDWireController

        db = tmp_path / "s.db"
        manager = get_manager(db)
        a = manager.create_sbc(name="a")
        b = manager.create_sbc(name="b")
        dev = manager.create_sdwire_device(
            name="sd1", serial_number="SN1", device_type="sdwire"
        )
        manager.assign_sdwire(a.id, dev.id)
        try:
            manager.assign_sdwire(b.id, dev.id)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"one SDWire can't be on two boards: {e}")
        manager.claim_sbc("a", "me", "s-me", "mcp-stdio", 600, "r", custody_id="me")
        manager.release_claim("a", "s-me")
        ctl = SDWireController(
            "SN1", "sdwire", sbc=manager.get_sbc(b.id), db=manager.db
        )
        with (
            patch.object(ctl, "_get_device", return_value=MagicMock()),
            audit.activity_context("cli:bob", "cli"),
        ):
            ctl.switch_to_host()
        blk = manager.get_custody("a", "me", full=True)
        assert blk["actions_since"] == [
            {"actor": "cli:bob", "counts": {"sdwire_to_host": 1}, "via": "b"}
        ], blk["actions_since"]
        with audit.activity_context("cli:root", "cli"):
            manager.unassign_sdwire(b.id)
        blk = manager.get_custody("a", "me", full=True)
        counted = [e for e in blk["actions_since"] if e["actor"] == "cli:bob"]
        assert counted == [
            {"actor": "cli:bob", "counts": {"sdwire_to_host": 1}, "via": "b"}
        ], blk["actions_since"]


class TestOldRestClients:
    def test_release_with_form_body_still_releases(self, tmp_path):
        """Before #85 the release route ignored its body; an old client
        posting a form (requests.post(url, data={...})) released fine."""
        db = tmp_path / "o.db"
        cfg = _cfg(tmp_path, db)
        get_manager(db).create_sbc(name="pi")
        app = create_app(load_config(cfg))
        app.config["TESTING"] = True
        c = app.test_client()
        assert c.post("/api/claims/pi", json={"reason": "x"}).status_code == 201
        resp = c.post("/api/claims/pi/release", data={"note": "done"})
        assert resp.status_code == 200, resp.get_json()
