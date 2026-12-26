"""Custody phase 3 (#87, spec #84): the dashboard's custody timeline and
badges.

The SBC detail page's "Custody" card shows the board's history over the
window labctl keeps: ResourceManager.get_custody with no identity, in
full. Its holders, declared changes and action counts must equal
``labctl custody <sbc> --json`` and ``GET /api/claims/<sbc>/custody``,
both with no arguments (D019 decision 2). The page is parsed (its data-*
attributes), not substring-matched.
"""

import json
import re
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core import audit, timeutil
from labctl.core.config import load_config
from labctl.core.custody import (
    CUSTODY_RECORDED_ONLY,
    short_agent_name,
    short_custody_id,
)
from labctl.core.manager import ResourceManager, get_manager
from labctl.core.models import PlugType, ReleaseStatement
from labctl.web.app import create_app
from labctl.web.views import CUSTODY_MAX_ACTORS, CUSTODY_MAX_HOLDERS, observed_parts
from tests.integration.test_custody_surfaces import _write_config
from tests.integration.test_web_claim_enforcement import _login, _make

# ------------------------------------------------------------------ parsing

_VOID = {"br", "img", "input", "meta", "link", "hr", "source", "wbr"}


class Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.parent = tag, dict(attrs), parent
        self.children = []
        self.content = []  # text and child nodes, in document order

    def text(self):
        return "".join(
            part if isinstance(part, str) else part.text() for part in self.content
        )

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def find_all(self, attr):
        return [n for n in self.walk() if attr in n.attrs and n is not self]

    def find(self, attr):
        found = self.find_all(attr)
        return found[0] if found else None

    def by_id(self, value):
        return next((n for n in self.walk() if n.attrs.get("id") == value), None)

    def ancestors(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root", [])
        self.current = self.root
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        self.current.content.append(node)
        if tag not in _VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        self.current.content.append(node)

    def handle_endtag(self, tag):
        node = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        if self.current.tag == "script":
            self.scripts.append(data)
        self.current.content.append(data)


def parse(html):
    tree = _Tree()
    tree.feed(html)
    return tree


def _holders(node):
    return [
        {
            "agent_name": h.attrs["data-agent"],
            "custody_id": h.attrs["data-custody-id"] or None,
            "acquired_at": h.attrs["data-acquired"] or None,
            "ended_at": h.attrs["data-ended-at"] or None,
            "ended": h.attrs["data-ended"],
            "functional": h.attrs["data-functional"] or None,
            "observed": (
                json.loads(h.attrs["data-observed"])
                if "data-observed" in h.attrs
                else "absent"
            ),
            "changes": [
                {
                    "category": c.attrs["data-category"],
                    "recorded_at": c.attrs["data-recorded-at"] or None,
                    "description": c.find("data-change-description").text(),
                    "revert_hint": (
                        c.find("data-change-revert").text()
                        if c.find("data-change-revert")
                        else None
                    ),
                }
                for c in h.find_all("data-change")
            ],
        }
        for h in node.find_all("data-holder")
    ]


def _periods(node):
    return [
        {
            "from": p.attrs["data-from"] or None,
            "to": p.attrs["data-to"] or None,
            "during": p.attrs["data-during"] == "true",
            "actions": [
                {
                    "actor": a.attrs["data-actor"],
                    "counts": {
                        c.attrs["data-label"]: int(c.attrs["data-count"])
                        for c in a.find_all("data-label")
                    },
                    **({"via": a.attrs["data-via"]} if "data-via" in a.attrs else {}),
                }
                for a in p.find_all("data-actor")
            ],
        }
        for p in node.find_all("data-period")
    ]


def _block_holders(block):
    return [
        {
            "agent_name": h["agent_name"],
            "custody_id": h["custody_id"],
            "acquired_at": h["acquired_at"],
            "ended_at": h["ended_at"],
            "ended": h["ended"],
            "functional": (h["statement"] or {}).get("functional"),
            "observed": h.get("observed", "absent"),
            "changes": [
                {
                    "category": c["category"],
                    "recorded_at": c["recorded_at"],
                    "description": c["description"],
                    "revert_hint": c["revert_hint"],
                }
                for c in h["changes"]
            ],
        }
        for h in block["holders_since"]
    ]


def _totals(entries):
    found = {}
    for entry in entries:
        key = (entry["actor"], entry.get("via"))
        for label, n in entry["counts"].items():
            found[(*key, label)] = found.get((*key, label), 0) + n
    return found


# ----------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def no_plug_reads():
    """The pages read power state from the plugs: none in these tests."""
    from labctl.power import PowerState

    with patch("labctl.web.views.PowerController") as cls:
        cls.from_plug.return_value.get_state.return_value = PowerState.UNKNOWN
        yield


@pytest.fixture
def env(tmp_path, clock):
    db, cfg = _write_config(tmp_path)
    manager = get_manager(db)
    manager.create_sbc(name="pi")
    manager.create_sbc(name="pi2")
    _added_long_ago(manager)
    return manager, cfg


def _added_long_ago(manager):
    """Boards added before the window start (as a lab's are): their
    history before it is gone."""
    manager.db.execute("UPDATE sbcs SET created_at = '2020-01-01 00:00:00'")


def _client(cfg):
    app = create_app(load_config(cfg))
    app.config["TESTING"] = True
    return app.test_client()


def _page(cfg, sbc="pi"):
    resp = _client(cfg).get(f"/sbc/{sbc}")
    assert resp.status_code == 200, resp.status_code
    return resp.get_data(as_text=True)


def _claim(manager, session, agent, custody=None, seconds=600, sbc="pi", **kw):
    return manager.claim_sbc(
        sbc_name=sbc,
        agent_name=agent,
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=seconds,
        reason=f"{agent} at work",
        custody_id=custody,
        **kw,
    )


def _act(manager, sbc, actor, action):
    board = manager.get_sbc_by_name(sbc)
    with audit.activity_context(actor, actor.split(":", 1)[0]):
        audit.Target(manager.db, board).record(action, "ok")


def _cycle(manager, sbc, actor):
    from labctl.actuators.runtime import power_cycle_with_bindings

    controller = MagicMock()
    controller.power_on.return_value = True
    controller.power_off.return_value = True
    with audit.activity_context(actor, actor.split(":", 1)[0]):
        power_cycle_with_bindings(
            manager,
            manager.get_sbc_by_name(sbc),
            controller,
            5,
            sleep_fn=lambda s: None,
        )


def _seed(manager, clock, holders=3, changes=5):
    """pi's history, oldest first: eve's action outside any claim; holder
    A ("task-a") declares ``changes`` changes, bob updates the board while
    A holds it, A releases it as not functional with a fingerprint; eve
    power-cycles pi2, which shares pi's plug outlet; B is force-released;
    C's claim expires (unswept); eve acts again. ``holders`` > 3 adds more
    released holders after C."""
    for name in ("pi", "pi2"):
        sbc = manager.get_sbc_by_name(name)
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.5", 1)
    clock.advance(10)
    _act(manager, "pi", "cli:eve", "sdwire_to_host")
    clock.advance(10)
    _claim(manager, "mcp-stdio:a", "A", custody="task-a")
    for i in range(changes):
        clock.advance(1)
        manager.record_change(
            "pi",
            "mcp-stdio:a",
            "software",
            f"installed package {i}",
            f"apt remove package-{i}" if i % 2 == 0 else None,
        )
    clock.advance(10)
    with audit.activity_context("cli:bob", "cli"):
        manager.update_sbc(manager.get_sbc_by_name("pi").id, description="bench 2")
    clock.advance(10)
    manager.release_claim(
        "pi",
        "mcp-stdio:a",
        statement=ReleaseStatement(
            summary="new kernel",
            functional="no",
            functional_state="no network",
            fingerprint={"uname -r": "6.7.0", "esp_sha": "abc"},
        ),
    )
    clock.advance(10)
    _cycle(manager, "pi2", "cli:eve")
    clock.advance(10)
    _claim(manager, "mcp-stdio:b", "B", acknowledge_nonfunctional=True)
    clock.advance(10)
    manager.force_release_claim("pi", "stuck")
    clock.advance(10)
    _claim(manager, "mcp-stdio:c", "C", seconds=60, acknowledge_nonfunctional=True)
    clock.advance(300)  # past C's deadline and the sweep's grace
    for i in range(holders - 3):
        _claim(manager, f"mcp-stdio:x{i}", f"X{i}", acknowledge_nonfunctional=True)
        clock.advance(5)
        manager.release_claim(
            "pi",
            f"mcp-stdio:x{i}",
            statement=ReleaseStatement(functional="yes"),
        )
        clock.advance(5)
    _act(manager, "pi", "cli:eve", "power_off")
    clock.advance(10)


def _cli_block(cfg):
    """``labctl custody pi --json``, the form the page matches (D019
    decision 2): the CLI's default identity has no claim on the board, so
    its window starts at the horizon too, with no baseline."""
    result = CliRunner().invoke(main, ["-c", str(cfg), "custody", "pi", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _custody_card(html):
    card = parse(html).root.by_id("custody")
    assert card is not None
    return card


# --------------------------------------------------------------- agreement


class TestAgreementWithTheCli:
    @pytest.mark.parametrize("holders", [3, 7])
    def test_holders_changes_and_counts(self, env, clock, holders):
        manager, cfg = env
        _seed(manager, clock, holders=holders)
        card = _custody_card(_page(cfg))
        block = _cli_block(cfg)
        assert block["baseline"] is None

        assert _holders(card) == _block_holders(block)
        assert len(block["holders_since"]) == holders
        # A released holder's observed state is on the page, as a line.
        released = [h for h in block["holders_since"] if "observed" in h]
        assert released
        by_agent = {h.attrs["data-agent"]: h for h in card.find_all("data-holder")}
        for holder in released:
            node = by_agent[holder["agent_name"]]
            line = node.find("data-observed-line").text()
            assert line == "At release: " + (
                " · ".join(observed_parts(holder["observed"])) or "nothing recorded"
            )
        # Every period, as the CLI's JSON places it, and the totals.
        assert _periods(card) == block["actions_by_period"]
        page_totals = {}
        for period in _periods(card):
            for key, n in _totals(period["actions"]).items():
                page_totals[key] = page_totals.get(key, 0) + n
        assert page_totals == _totals(block["actions_since"])
        # The seeded history is all there.
        assert ("cli:eve", "pi2", "power_cycle") in page_totals
        assert ("cli:bob", None, "update_sbc") in page_totals
        assert {h["ended"] for h in block["holders_since"]} >= {
            "released",
            "force-released",
            "expired",
        }
        # The fingerprint, key by key.
        fp = {
            row.attrs["data-fingerprint-key"]: row.children[1].text()
            for row in card.find_all("data-fingerprint-key")
        }
        assert fp == (block["last_fingerprint"] or {})

    def test_same_as_the_rest_route(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        rest = _client(cfg).get("/api/claims/pi/custody").get_json()
        assert rest["baseline"] is None
        assert _holders(card) == _block_holders(rest)
        assert _periods(card) == rest["actions_by_period"]

    def test_page_uses_no_identity(self, env, clock):
        """The page is nobody's custody: the core call it makes."""
        manager, cfg = env
        _seed(manager, clock)
        with patch.object(
            ResourceManager, "get_custody", wraps=manager.get_custody
        ) as spy:
            _page(cfg)
        [call] = spy.call_args_list
        assert call.args[1] is None
        assert call.kwargs["since"] is None and call.kwargs["full"] is True
        assert call.kwargs["retention_days"] == 30
        assert call.kwargs["board_history"] is True

    def test_one_snapshot(self, env, clock):
        """The block, the badge's status and the last not-functional
        release are read from one database snapshot (one connection)."""
        manager, cfg = env
        _seed(manager, clock)
        seen = {}

        def spying(name):
            original = getattr(ResourceManager, name)

            def wrapper(self, *args, **kwargs):
                seen[name] = self.db._snapshot.get()
                return original(self, *args, **kwargs)

            return patch.object(ResourceManager, name, wrapper)

        with (
            spying("get_custody"),
            spying("custody_status"),
            spying("last_nonfunctional_release"),
        ):
            _page(cfg)
        assert set(seen) == {
            "get_custody",
            "custody_status",
            "last_nonfunctional_release",
        }
        conns = set(map(id, seen.values()))
        assert None not in seen.values() and len(conns) == 1


# -------------------------------------------------------------- the content


class TestCard:
    def test_newest_first_with_gaps_between(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        timeline = card.find_all("data-holder")
        assert [h.attrs["data-agent"] for h in timeline] == ["C", "B", "A"]
        # The order of everything in the timeline: after C, eve's
        # power_off; ... between A and B, eve's cycle through pi2; during
        # A, bob; before A, eve's SD switch.
        order = []
        for node in card.walk():
            if "data-holder" in node.attrs:
                order.append(node.attrs["data-agent"])
            elif "data-actor" in node.attrs:
                order.append(node.attrs["data-actor"])
        assert order == [
            "cli:eve",
            "C",
            "B",
            "cli:eve",
            "A",
            "cli:bob",
            "cli:eve",
            "internal",  # the plug assignments
        ]
        bob = next(n for n in card.find_all("data-actor") if "bob" in n.text())
        period = next(a for a in bob.ancestors() if "data-period" in a.attrs)
        assert period.attrs["data-during"] == "true"

    def test_statement_and_ended_without_one(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        by_agent = {h.attrs["data-agent"]: h for h in card.find_all("data-holder")}
        a = by_agent["A"].text()
        assert "new kernel" in a and "no network" in a
        assert by_agent["A"].attrs["data-functional"] == "no"
        functional = next(
            n
            for n in by_agent["A"].walk()
            if "status-functional-no" in n.attrs.get("class", "")
        )
        assert functional.text() == "no"
        b = by_agent["B"].text()
        assert "ended without a statement (force-released); state unknown" in b
        c = by_agent["C"].text()
        assert "ended without a statement (expired); state unknown" in c

    def test_via_shared_hardware_and_counts(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        [via] = [n for n in card.find_all("data-actor") if "data-via" in n.attrs]
        assert via.attrs["data-via"] == "pi2"
        text = " ".join(via.text().split())
        assert "on pi2, which shares hardware" in text
        assert "power_cycle ×1" in text

    @pytest.mark.parametrize("raw", [True, False], ids=["relay", "port"])
    def test_via_a_relay_or_port_is_not_called_a_board(self, env, clock, raw):
        """#99, on the page and in the CLI's line."""
        from labctl.cli import _custody_actions_line

        manager, cfg = env
        _seed(manager, clock)
        sbc = manager.get_sbc_by_name("pi")
        extra = {"channel_id": 999} if raw else {}
        name, kind = ("relay1[0]", "relay") if raw else ("bench", "port")
        with audit.activity_context("cli:zed", "cli"):
            audit.record_on_sharers(
                manager.db,
                [sbc],
                "actuator_set" if raw else "serial_send",
                "ok",
                via=name,
                **extra,
            )
        [entry] = [
            e
            for e in manager.get_custody("pi", "nobody", full=True)["actions_since"]
            if e["actor"] == "cli:zed"
        ]
        assert entry[f"via_{kind}"] == name and "via" not in entry
        assert _custody_actions_line(entry).endswith(f" x1 (via {kind} {name})")
        [node] = [
            n
            for n in _custody_card(_page(cfg)).find_all("data-actor")
            if n.attrs["data-actor"] == "cli:zed"
        ]
        assert "data-via" not in node.attrs
        text = " ".join(node.text().split())
        assert f"via {kind} {name}:" in text and "shares hardware" not in text

    def test_custody_id_shortened_with_full_title(self, env, clock):
        manager, cfg = env
        long_id = "task-" + "x" * 60 + "-tail-0123456789"
        _claim(manager, "mcp-stdio:a", "A", custody=long_id)
        clock.advance(5)
        manager.release_claim("pi", "mcp-stdio:a")
        card = _custody_card(_page(cfg))
        [holder] = card.find_all("data-holder")
        code = next(n for n in holder.walk() if n.tag == "code")
        assert code.attrs["title"] == long_id
        assert code.text() == short_custody_id(long_id)
        assert code.text().endswith("tail-0123456789") and "…" in code.text()

    def test_history_incomplete_note(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        note = card.find("data-history-incomplete")
        assert note is not None
        assert note.text().startswith("History incomplete before ")

    def test_recorded_only_note(self, env):
        manager, cfg = env
        html = _page(cfg)
        assert CUSTODY_RECORDED_ONLY.replace("'", "&#39;") in html

    def test_empty_state(self, env):
        manager, cfg = env
        card = _custody_card(_page(cfg))
        assert card.find("data-custody-empty") is not None
        assert card.find_all("data-holder") == []
        assert card.find_all("data-period") == []
        assert "Last fingerprint" not in card.text()

    def test_claims_disabled(self, tmp_path, clock):
        db, cfg = _write_config(tmp_path, enabled=True)
        manager = get_manager(db)
        manager.create_sbc(name="pi")
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim("pi", "mcp-stdio:a")
        clock.advance(5)
        _act(manager, "pi", "cli:eve", "power_on")
        cfg.write_text(cfg.read_text().replace("enabled: true", "enabled: false"))
        assert load_config(cfg).claims.enabled is False
        card = _custody_card(_page(cfg))
        assert "Claims are disabled; only actions are recorded now." in card.text()
        assert "Earlier holders are still shown." in card.text()
        # The holder recorded before is still shown, and the actions.
        assert [h.attrs["data-agent"] for h in card.find_all("data-holder")] == ["A"]
        assert [a.attrs["data-actor"] for a in card.find_all("data-actor")] == [
            "cli:eve"
        ]

    def test_claims_disabled_no_ack_badge_nor_claiming_clause(self, tmp_path, clock):
        db, cfg = _write_config(tmp_path, enabled=True)
        manager = get_manager(db)
        manager.create_sbc(name="pi")
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        notice = parse(_page(cfg)).root.by_id("last-release-nonfunctional")
        assert "Claiming:" in notice.text()
        # And a board needing none now: no quiet "Ack required" either.
        manager.create_sbc(name="quiet")
        manager.update_sbc(
            manager.get_sbc_by_name("quiet").id, custody_ack_required=True
        )
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        assert [
            n.text() for n in _card_of(tree, "quiet").find_all("data-ack-required")
        ] == ["Ack required"]
        cfg.write_text(cfg.read_text().replace("enabled: true", "enabled: false"))
        for page in ("/", "/sbc/pi"):
            tree = parse(_client(cfg).get(page).get_data(as_text=True)).root
            assert tree.find_all("data-ack-required") == []
            assert list(_badges(tree)) == ["not_functional"]
        notice = parse(_page(cfg)).root.by_id("last-release-nonfunctional")
        text = " ".join(notice.text().split())
        assert text.startswith("Last released not functional by A at ")
        assert "Claiming" not in text and "acknowledge" not in text

    def test_claims_disabled_actions_only(self, tmp_path, clock):
        db, cfg = _write_config(tmp_path, enabled=False)
        manager = get_manager(db)
        manager.create_sbc(name="pi")
        _act(manager, "pi", "cli:eve", "power_on")
        card = _custody_card(_page(cfg))
        assert "Claims are disabled; only actions are recorded now." in card.text()
        assert card.find_all("data-holder") == []
        assert [p["actions"] for p in _periods(card)] == [
            [{"actor": "cli:eve", "counts": {"power_on": 1}}]
        ]

    def test_warning_carried_by_the_holder(self, env, clock):
        """The warned holder rendered: its highlight and note say it, the
        card has no warning line repeating them."""
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        assert card.find("data-custody-warning") is None
        c = next(
            h for h in card.find_all("data-holder") if h.attrs["data-agent"] == "C"
        )
        assert "custody-holder-unstated" in c.attrs["class"]
        assert "ended without a statement (expired); state unknown" in c.text()

    def test_warning_line_when_the_holder_is_not_rendered(self, env, clock):
        """The warned holder outside the window: the alert at the top still
        says how it ended, linking to the card."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A", seconds=60)
        clock.advance(timedelta(days=31).total_seconds())
        tree = parse(_page(cfg)).root
        card = tree.by_id("custody")
        assert card.find_all("data-holder") == []
        line = tree.find("data-custody-warning")
        assert card not in list(line.ancestors())
        assert " ".join(line.text().split()) == (
            "No statement: last holder A ended without a statement (expired); "
            "state unknown. Custody"
        )
        link = next(n for n in line.walk() if n.tag == "a")
        assert link.attrs["href"] == "#custody"

    def test_custody_failure_keeps_the_page(self, env, clock):
        manager, cfg = env
        with patch.object(
            ResourceManager, "get_custody", side_effect=RuntimeError("secret-xyz")
        ):
            html = _page(cfg)
        card = _custody_card(html)
        assert "Custody unavailable (see the server log)." in card.text()
        assert "secret-xyz" not in card.text()
        assert "Power Control" in html


# ------------------------------------------------------- long histories


class TestShowMore:
    def test_five_holders_then_details(self, env, clock):
        manager, cfg = env
        _seed(manager, clock, holders=8)
        card = _custody_card(_page(cfg))
        details = [n for n in card.walk() if n.tag == "details"]
        earlier = next(
            d for d in details if "custody-earlier" in d.attrs.get("class", "")
        )
        summary = next(n for n in earlier.children if n.tag == "summary")
        assert summary.text() == "Show 3 earlier holders"
        inside = [h.attrs["data-agent"] for h in earlier.find_all("data-holder")]
        outside = [
            h.attrs["data-agent"]
            for h in card.find_all("data-holder")
            if earlier not in list(h.ancestors())
        ]
        assert outside == ["X4", "X3", "X2", "X1", "X0"]
        assert inside == ["C", "B", "A"]

    def test_four_holders_no_details(self, env, clock):
        manager, cfg = env
        _seed(manager, clock, holders=5)
        card = _custody_card(_page(cfg))
        assert not any(
            "custody-earlier" in n.attrs.get("class", "") for n in card.walk()
        )

    @pytest.mark.parametrize("changes, hidden", [(3, 0), (4, 1), (5, 2)])
    def test_three_changes_then_details(self, env, clock, changes, hidden):
        manager, cfg = env
        _seed(manager, clock, changes=changes)
        card = _custody_card(_page(cfg))
        a = next(
            h for h in card.find_all("data-holder") if h.attrs["data-agent"] == "A"
        )
        assert len(a.find_all("data-change")) == changes
        # Every change is in the holder's details row; the ones past three
        # in a "more declared changes" inside it.
        in_details = [
            c
            for c in a.find_all("data-change")
            if sum(n.tag == "details" for n in c.ancestors()) == 2
        ]
        assert len(in_details) == hidden
        if hidden:
            assert f"{hidden} more declared change" in a.text()

    def test_three_actors_then_details(self, env, clock):
        manager, cfg = env
        for i in range(5):
            _act(manager, "pi", f"cli:user{i}", "power_on")
        card = _custody_card(_page(cfg))
        [period] = card.find_all("data-period")
        actors = period.find_all("data-actor")
        assert len(actors) == 5
        hidden = [a for a in actors if any(n.tag == "details" for n in a.ancestors())]
        assert [a.attrs["data-actor"] for a in hidden] == ["cli:user3", "cli:user4"]
        assert "2 more actors" in period.text()

    def test_fingerprint_details(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        # In the details of A, the newest holder with a statement (B and C
        # have none); the footer says where, linking to it.
        a = next(
            h for h in card.find_all("data-holder") if h.attrs["data-agent"] == "A"
        )
        fp = a
        assert a.find("data-fingerprint").text() == "Fingerprint at release (2 keys):"
        when = timeutil.db_local(a.attrs["data-ended-at"])
        source = card.find("data-fingerprint-source")
        assert " ".join(source.text().split()) == (
            f"Last fingerprint · 2 keys · from A at {when} (in its details)"
        )
        link = next(n for n in source.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{a.attrs['id']}"
        assert len(card.find_all("data-fingerprint-key")) == 2
        rows = {
            r.attrs["data-fingerprint-key"]: [c.text() for c in r.children]
            for r in fp.find_all("data-fingerprint-key")
        }
        assert rows == {
            "uname -r": ["uname -r", "6.7.0"],
            "esp_sha": ["esp_sha", "abc"],
        }

    def test_fingerprint_from_a_release_before_the_window(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(fingerprint={"k": "v"}),
        )
        clock.advance(timedelta(days=31).total_seconds())
        _claim(manager, "mcp-stdio:b", "B")
        manager.force_release_claim("pi", "stuck")
        card = _custody_card(_page(cfg))
        assert [h.attrs["data-agent"] for h in card.find_all("data-holder")] == ["B"]
        fp = next(
            n for n in card.walk() if "custody-fingerprint" in n.attrs.get("class", "")
        )
        summary = next(n for n in fp.children if n.tag == "summary")
        horizon = timeutil.db_local(card.attrs["data-window-start"])
        assert summary.text() == (
            f"Last fingerprint · 1 key · from a release before {horizon}"
        )
        assert [
            r.attrs["data-fingerprint-key"] for r in fp.find_all("data-fingerprint-key")
        ] == ["k"]

    def test_long_text_is_not_truncated(self, env, clock):
        manager, cfg = env
        long = "word " * 150 + "unbroken" * 100
        _claim(manager, "mcp-stdio:a", "A")
        manager.record_change("pi", "mcp-stdio:a", "boot", long[:1000])
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(summary=long[:2000])
        )
        card = _custody_card(_page(cfg))
        [holder] = card.find_all("data-holder")
        assert long[:2000].strip() in holder.text()
        [change] = holder.find_all("data-change")
        assert change.find("data-change-description").text() == long[:1000].strip()


# ---------------------------------------------- the not-functional release


class TestNotFunctionalNotice:
    """Phase 2's notice, one line at the top of the page (where its
    section was), linking to the highlighted holder."""

    def _break(self, manager, clock, state="dead"):
        _claim(manager, "mcp-stdio:a", "breaker", custody="task-a")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(functional="no", functional_state=state),
        )

    def test_at_the_top_linking_to_the_holder(self, env, clock):
        manager, cfg = env
        self._break(manager, clock)
        tree = parse(_page(cfg)).root
        card = tree.by_id("custody")
        notice = tree.by_id("last-release-nonfunctional")
        assert notice is not None and card not in list(notice.ancestors())
        assert notice.attrs["class"] == "alert alert-error custody-alert"
        text = " ".join(notice.text().split())
        assert text.startswith("Last released not functional by breaker at ")
        assert "Claiming: no acknowledgement required" in text
        # Before the detail grid, as Phase 2's section was.
        order = [
            n
            for n in tree.walk()
            if n.attrs.get("id") or "detail-grid" in n.attrs.get("class", "")
        ]
        ids = [n.attrs.get("id") or "grid" for n in order]
        assert ids.index("last-release-nonfunctional") < ids.index("grid")
        # Highlighted in the timeline and linked; the alert always says
        # what is broken (its state), also when the holder is shown.
        [holder] = card.find_all("data-holder")
        assert "custody-holder-flagged" in holder.attrs["class"]
        link = next(n for n in notice.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{holder.attrs['id']}"
        assert ": dead. See it in custody" in text and "dead" in holder.text()
        assert card.find("data-custody-warning") is None
        assert "Last released not functional" not in card.text()

    def test_ack_required_line(self, env, clock):
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)
        self._break(manager, clock)
        notice = parse(_page(cfg)).root.by_id("last-release-nonfunctional")
        assert "Claiming: requires an acknowledgement" in " ".join(
            notice.text().split()
        )

    def test_older_than_the_window_carries_the_state(self, env, clock):
        manager, cfg = env
        self._break(manager, clock)
        clock.advance(timedelta(days=31).total_seconds())
        tree = parse(_page(cfg)).root
        assert tree.by_id("custody").find_all("data-holder") == []
        notice = tree.by_id("last-release-nonfunctional")
        text = " ".join(notice.text().split())
        assert "breaker" in text and ": dead." in text
        link = next(n for n in notice.walk() if n.tag == "a")
        assert link.attrs["href"] == "#custody"

    def test_among_the_earlier_holders_still_linked(self, env, clock):
        manager, cfg = env
        self._break(manager, clock)
        for i in range(5):
            clock.advance(5)
            _claim(manager, f"mcp-stdio:{i}", f"lost{i}")
            manager.force_release_claim("pi", "stuck")
        tree = parse(_page(cfg)).root
        notice = tree.by_id("last-release-nonfunctional")
        [flagged] = [
            h
            for h in tree.by_id("custody").find_all("data-holder")
            if "custody-holder-flagged" in h.attrs["class"]
        ]
        assert flagged.attrs["data-agent"] == "breaker"
        assert any(n.tag == "details" for n in flagged.ancestors())
        link = next(n for n in notice.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{flagged.attrs['id']}"

    def test_beyond_the_rendered_holders_carries_the_state(self, env, clock):
        manager, cfg = env
        self._break(manager, clock)
        for i in range(CUSTODY_MAX_HOLDERS):
            clock.advance(5)
            _claim(manager, f"mcp-stdio:{i}", f"lost{i}")
            manager.force_release_claim("pi", "stuck")
        tree = parse(_page(cfg)).root
        notice = tree.by_id("last-release-nonfunctional")
        assert ": dead." in " ".join(notice.text().split())
        link = next(n for n in notice.walk() if n.tag == "a")
        assert link.attrs["href"] == "#custody"


class TestWarnedHolders:
    """Each badge leads to its own holder: #custody-not-functional (the
    last release statement's, saying no) and #custody-no-statement (the
    last ended claim's, with none)."""

    def test_no_statement_holder_highlighted_and_badge_lands_on_it(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="yes")
        )
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B")
        manager.force_release_claim("pi", "stuck")
        clock.advance(5)
        _claim(manager, "mcp-stdio:c", "C")  # holds it now
        tree = parse(_page(cfg)).root
        holders = {
            h.attrs["data-agent"]: h
            for h in tree.by_id("custody").find_all("data-holder")
        }
        assert "custody-holder-unstated" in holders["B"].attrs["class"]
        assert "custody-holder-unstated" not in holders["C"].attrs["class"]
        assert "custody-holder-unstated" not in holders["A"].attrs["class"]
        anchor = tree.by_id("custody-no-statement")
        assert holders["B"] in list(anchor.ancestors())
        assert tree.by_id("custody-not-functional") is None
        [badge] = _badges(tree).values()
        assert badge.attrs["href"] == "#custody-no-statement"
        dash = parse(_client(cfg).get("/").get_data(as_text=True)).root
        [badge] = _badges(_card_of(dash, "pi")).values()
        assert badge.attrs["href"] == "/sbc/pi#custody-no-statement"

    def test_not_functional_holder(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        tree = parse(_page(cfg)).root
        [holder] = tree.by_id("custody").find_all("data-holder")
        assert holder.attrs["class"].split()[-1] == "custody-holder-flagged"
        assert holder in list(tree.by_id("custody-not-functional").ancestors())
        assert tree.by_id("custody-no-statement") is None

    def test_both_holders_highlighted(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        tree = parse(_page(cfg)).root
        holders = {
            h.attrs["data-agent"]: h
            for h in tree.by_id("custody").find_all("data-holder")
        }
        assert "custody-holder-flagged" in holders["A"].attrs["class"]
        assert "custody-holder-unstated" in holders["C"].attrs["class"]
        assert holders["B"].attrs["class"] == "custody-holder"
        assert holders["A"] in list(tree.by_id("custody-not-functional").ancestors())
        assert holders["C"] in list(tree.by_id("custody-no-statement").ancestors())
        header = next(
            n for n in tree.walk() if "page-header" in n.attrs.get("class", "")
        )
        assert [(k, b.attrs["href"]) for k, b in _badges(header).items()] == [
            ("not_functional", "#custody-not-functional"),
            ("no_statement", "#custody-no-statement"),
        ]

    def test_anchors_fall_back_when_not_rendered(self, env, clock):
        """Both claims older than the window: both anchors are the alert's
        lines at the top."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B", seconds=60)
        clock.advance(timedelta(days=31).total_seconds())
        tree = parse(_page(cfg)).root
        assert tree.by_id("custody").find_all("data-holder") == []
        nf = tree.by_id("custody-not-functional")
        assert tree.by_id("last-release-nonfunctional") in list(nf.ancestors())
        ns = tree.by_id("custody-no-statement")
        line = next(n for n in ns.ancestors() if "data-custody-warning" in n.attrs)
        assert tree.by_id("last-release-nonfunctional") in list(line.ancestors())
        assert "B ended without a statement" in line.text()


# ------------------------------------------------------------------ badges


def _badges(node):
    return {
        n.attrs["data-custody-badge"]: n for n in node.find_all("data-custody-badge")
    }


def _card_of(tree, sbc):
    for node in tree.walk():
        if "sbc-card" in node.attrs.get("class", "").split():
            link = next(
                (n for n in node.walk() if n.tag == "a" and n.text() == sbc), None
            )
            if link is not None:
                return node
    raise AssertionError(f"no card for {sbc}")


class TestBadges:
    def test_dashboard_and_detail(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(functional="no", functional_state="dead"),
        )
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        pi = _badges(_card_of(tree, "pi"))
        assert list(pi) == ["not_functional"]
        assert pi["not_functional"].text() == "Not functional"
        assert pi["not_functional"].attrs["title"] == (
            "The last release statement said functional: no"
        )
        assert pi["not_functional"].attrs["href"] == "/sbc/pi#custody-not-functional"
        assert _badges(_card_of(tree, "pi2")) == {}

        detail = parse(_page(cfg)).root
        header = next(
            n for n in detail.walk() if "page-header" in n.attrs.get("class", "")
        )
        [badge] = _badges(header).values()
        assert badge.attrs["href"] == "#custody-not-functional"
        assert badge.attrs["title"] == pi["not_functional"].attrs["title"]

    def test_both_on_the_dashboard(self, env, clock):
        """The last statement said no and the holder after it made none
        (expired): both badges, in order, after the status badge."""
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B", seconds=60, acknowledge_nonfunctional=True)
        clock.advance(120)
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        card = _card_of(tree, "pi")
        classes = [
            n.attrs["class"]
            for n in card.walk()
            if n.attrs.get("class", "").startswith("status-badge")
        ]
        assert [c.split()[1] for c in classes] == [
            "status-unknown",
            "status-custody-not-functional",
            "status-custody-no-statement",
            "status-custody-ack-needed",
        ]
        # Compact on the dashboard; the title has the sentence.
        [ack] = card.find_all("data-ack-required")
        assert ack.text() == "Ack needed"
        assert "requires an acknowledgement" in ack.attrs["title"]
        badges = _badges(card)
        assert badges["no_statement"].attrs["title"] == (
            "last holder B ended without a statement (expired); state unknown"
        )
        # A later "yes" clears Not functional (and the ack); no statement
        # goes as that release is the last end.
        clock.advance(300)  # past the expiry grace: B can be claimed over
        _claim(manager, "mcp-stdio:c", "C", acknowledge_nonfunctional=True)
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:c", statement=ReleaseStatement(functional="yes")
        )
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        assert _badges(_card_of(tree, "pi")) == {}
        assert [
            n.text() for n in _card_of(tree, "pi").find_all("data-ack-required")
        ] == ["Ack required"]

    def test_no_statement(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A", seconds=60)
        clock.advance(120)  # expired, unswept
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        badges = _badges(_card_of(tree, "pi"))
        assert list(badges) == ["no_statement"]
        assert badges["no_statement"].text() == "No statement"
        # The custody block's warning is the same text.
        block = manager.get_custody("pi", None, full=True, board_history=True)
        assert badges["no_statement"].attrs["title"] == block["warning"]

    @pytest.mark.parametrize("functional", ["yes", "unknown"])
    def test_no_badge(self, env, clock, functional):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional=functional)
        )
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        assert _badges(_card_of(tree, "pi")) == {}
        assert _badges(parse(_page(cfg)).root) == {}

    def test_ack_indicator(self, env, clock):
        """Configured only: a quiet "Ack required" on the dashboard,
        nothing on the detail page (its Basic Information row says it). A
        claim needing it now: "Ack needed" on the dashboard, "Ack needed
        to claim" on the detail page."""
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)

        def indicator(page):
            tree = parse(_client(cfg).get(page).get_data(as_text=True)).root
            scope = _card_of(tree, "pi") if page == "/" else tree
            return [
                (n.attrs["data-ack-required"], n.text(), n.attrs["class"])
                for n in scope.find_all("data-ack-required")
            ]

        assert indicator("/") == [
            ("set", "Ack required", "status-badge status-custody-ack-set")
        ]
        assert indicator("/sbc/pi") == []
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        cls = "status-badge status-custody-ack-needed"
        assert indicator("/") == [("pending", "Ack needed", cls)]
        assert indicator("/sbc/pi") == [("pending", "Ack needed to claim", cls)]
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        assert _card_of(tree, "pi2").find_all("data-ack-required") == []

    def test_status_failure_keeps_the_dashboard(self, env, clock):
        manager, cfg = env
        with patch.object(
            ResourceManager, "custody_status", side_effect=RuntimeError("io")
        ):
            resp = _client(cfg).get("/")
            detail = _client(cfg).get("/sbc/pi")
        assert resp.status_code == 200 and detail.status_code == 200
        assert "data-custody-badge" not in resp.get_data(as_text=True)


# --------------------------------------------------------- hostile input

HOSTILE = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'


class TestEscaping:
    def test_every_user_supplied_field(self, env, clock):
        manager, cfg = env
        custody_id = "id" + HOSTILE
        manager.claim_sbc(
            sbc_name="pi",
            agent_name="agent" + HOSTILE,
            session_id="mcp-stdio:evil",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="reason" + HOSTILE,
            custody_id=custody_id,
        )
        manager.record_change(
            "pi", "mcp-stdio:evil", "other", "desc" + HOSTILE, "hint" + HOSTILE
        )
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:evil",
            statement=ReleaseStatement(
                summary="summary" + HOSTILE,
                functional="no",
                functional_state="state" + HOSTILE,
                fingerprint={"key" + HOSTILE: "value" + HOSTILE},
            ),
        )
        clock.advance(5)
        _act(manager, "pi", "cli:actor" + HOSTILE, "power_on")
        for page in ("/sbc/pi", "/"):
            html = _client(cfg).get(page).get_data(as_text=True)
            assert "<script>alert" not in html
            assert "<img src=x" not in html
            tree = parse(html)
            assert not any("alert" in s for s in tree.scripts)
            assert not any(n.tag == "img" for n in tree.root.walk())
            assert not any("onerror" in n.attrs for n in tree.root.walk())
        # The texts round-trip through escaping as they were given.
        card = _custody_card(_page(cfg))
        [holder] = card.find_all("data-holder")
        assert holder.attrs["data-agent"] == "agent" + HOSTILE
        assert holder.attrs["data-custody-id"] == custody_id
        text = holder.text()
        for part in ("reason", "summary", "state", "desc", "hint"):
            assert part + HOSTILE in text
        [actor] = card.find_all("data-actor")
        assert actor.attrs["data-actor"] == "cli:actor" + HOSTILE
        [row] = card.find_all("data-fingerprint-key")
        assert row.attrs["data-fingerprint-key"] == "key" + HOSTILE
        assert [c.text() for c in row.children] == ["key" + HOSTILE, "value" + HOSTILE]

    def test_via_board_name_escaped(self, env, clock):
        manager, cfg = env
        evil = manager.create_sbc(name="b" + '"><b>x</b>')
        for sbc in (manager.get_sbc_by_name("pi"), evil):
            manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.7", 1)
        clock.advance(5)
        _cycle(manager, evil.name, "cli:eve")
        html = _page(cfg)
        assert "<b>x</b>" not in html
        card = _custody_card(html)
        [via] = [n for n in card.find_all("data-actor") if "data-via" in n.attrs]
        assert via.attrs["data-via"] == evil.name


# -------------------------------------------------------------------- access


class TestAccess:
    def test_login_required_with_auth(self, tmp_path):
        app, client, manager = _make(tmp_path)
        manager.create_sbc(name="pi")
        resp = client.get("/sbc/pi")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_any_role_may_read_it(self, tmp_path):
        app, client, manager = _make(tmp_path)
        manager.create_sbc(name="pi")
        _login(client, "bot")  # the agent role, not an operator
        resp = client.get("/sbc/pi")
        assert resp.status_code == 200
        assert parse(resp.get_data(as_text=True)).root.by_id("custody") is not None

    def test_open_without_auth(self, env):
        manager, cfg = env
        assert _custody_card(_page(cfg)) is not None


# ------------------------------------------- review follow-ups (#87 round 2)


class TestObservedLine:
    def test_parts(self):
        observed = {
            "power": {"state": "on", "at": "x", "source": "action"},
            "sdwire": {"name": "sw", "position": "dut"},
            "image_flashed": {"image": "foo.img", "sha256": None},
            "relays": [
                {"purpose": "reset", "state": "off"},
                {"purpose": "recovery", "state": None},
            ],
        }
        assert observed_parts(observed) == [
            "power on",
            "SD card on dut",
            "image foo.img",
            "relays reset=off, recovery=unknown",
        ]
        assert observed_parts(None) == []
        # Power on record as nothing: unknown, as an SDWire with no
        # position is; no SDWire, or a part missing: left out.
        assert observed_parts({"power": None, "relays": []}) == ["power unknown"]
        assert observed_parts({"power": {"at": None}}) == ["power unknown"]
        assert observed_parts({"sdwire": {"name": "sw", "position": None}}) == [
            "SD card on unknown"
        ]
        assert observed_parts({"sdwire": {"name": "sw"}}) == ["SD card on unknown"]
        assert observed_parts({"sdwire": None, "image_flashed": None}) == []
        assert observed_parts({"relays": []}) == []
        assert observed_parts({"image_flashed": {"sha256": "abc"}}) == []
        assert observed_parts({"image_flashed": {"image": None}}) == []

    def test_on_the_page(self, env, clock):
        manager, cfg = env
        _act(manager, "pi", "cli:eve", "power_on")
        clock.advance(5)
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="yes")
        )
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B")
        manager.force_release_claim("pi", "stuck")
        card = _custody_card(_page(cfg))
        by_agent = {h.attrs["data-agent"]: h for h in card.find_all("data-holder")}
        line = by_agent["A"].find("data-observed-line")
        assert line.text() == "At release: power on"
        assert "custody-meta" in line.attrs["class"]
        # Ended without a release: no observed state, no line.
        assert by_agent["B"].find("data-observed-line") is None


class TestBadgeOrderAndShape:
    def test_status_badge_first_everywhere(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        dash = parse(_client(cfg).get("/").get_data(as_text=True)).root
        detail = parse(_page(cfg)).root
        header = next(
            n for n in detail.walk() if "page-header" in n.attrs.get("class", "")
        )
        for scope in (_card_of(dash, "pi"), header):
            badges = [
                n.attrs["class"]
                for n in scope.walk()
                if n.attrs.get("class", "").startswith("status-badge")
            ]
            assert badges[0].startswith("status-badge status-unknown")
            assert "status-custody-not-functional" in badges[1]

    def test_newest_active_previous_expired(self, env, clock):
        """The newest claim holds the board; the one before expired: the
        badge is about the expired one (no statement)."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A", seconds=60)
        clock.advance(300)
        manager.expire_stale_claims(grace_seconds=0)
        _claim(manager, "mcp-stdio:b", "B")
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        badges = _badges(_card_of(tree, "pi"))
        assert list(badges) == ["no_statement"]
        assert "last holder A ended without a statement (expired)" in (
            badges["no_statement"].attrs["title"]
        )

    def test_detail_badge_is_the_blocks_warning(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        tree = parse(_page(cfg)).root
        header = next(
            n for n in tree.walk() if "page-header" in n.attrs.get("class", "")
        )
        badge = _badges(header)["no_statement"]
        block = manager.get_custody("pi", None, full=True, board_history=True)
        assert badge.attrs["title"] == block["warning"]


class TestTexts:
    def test_empty_board_one_line(self, env):
        manager, cfg = env
        card = _custody_card(_page(cfg))
        [line] = card.find_all("data-custody-empty")
        assert line.attrs["class"] == "text-muted"
        text = line.text()
        assert text.startswith("Nothing recorded since ")
        assert text.endswith("(labctl keeps no older custody history).")
        assert card.find("data-history-incomplete") is None
        assert card.find("data-fingerprint-none") is None

    def test_release_without_fingerprint(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="yes")
        )
        card = _custody_card(_page(cfg))
        assert card.find("data-fingerprint-none").text() == (
            "The last release gave no fingerprint."
        )

    def test_no_release_in_the_window(self, env, clock):
        manager, cfg = env
        _act(manager, "pi", "cli:eve", "power_on")
        card = _custody_card(_page(cfg))
        assert (
            card.find("data-fingerprint-none")
            .text()
            .startswith("No release recorded since ")
        )


class TestBounds:
    def test_at_most_fifty_holders(self, env, clock):
        manager, cfg = env
        total = CUSTODY_MAX_HOLDERS + 4
        for i in range(total):
            _claim(manager, f"mcp-stdio:{i}", f"h{i}")
            clock.advance(2)
            _act(manager, "pi", "cli:eve", "power_on")  # under h{i}: by others
            manager.release_claim("pi", f"mcp-stdio:{i}")
            clock.advance(2)
            _act(manager, "pi", "cli:eve", "power_off")  # between holders
            clock.advance(2)
        card = _custody_card(_page(cfg))
        holders = card.find_all("data-holder")
        assert len(holders) == CUSTODY_MAX_HOLDERS
        assert holders[0].attrs["data-agent"] == f"h{total - 1}"
        [line] = card.find_all("data-custody-omitted")
        assert line.attrs["data-custody-omitted"] == "4"
        text = " ".join(line.text().split())
        assert text.startswith("+4 more holders: see ")
        assert "labctl custody pi --json" in text
        assert "GET /api/claims/pi/custody" in text
        # 5 shown, 45 in the details.
        earlier = next(
            n for n in card.walk() if "custody-earlier" in n.attrs.get("class", "")
        )
        assert len(earlier.find_all("data-holder")) == CUSTODY_MAX_HOLDERS - 5
        summary = next(n for n in earlier.children if n.tag == "summary")
        assert summary.text() == f"Show {CUSTODY_MAX_HOLDERS - 5} earlier holders"
        # The actions before the holders shown are one period; every
        # action is counted once.
        block = _cli_block(cfg)
        totals = {}
        for period in _periods(card):
            for key, n in _totals(period["actions"]).items():
                totals[key] = totals.get(key, 0) + n
        assert totals == _totals(block["actions_since"])
        last = _periods(card)[-1]
        assert last["to"] == holders[-1].attrs["data-acquired"]
        # The rendered holders are the CLI's newest 50, exactly.
        assert _holders(card) == _block_holders(block)[:CUSTODY_MAX_HOLDERS]

    def test_actors_per_period_capped(self, env, clock):
        manager, cfg = env
        total = CUSTODY_MAX_ACTORS + 3
        for i in range(total):
            _act(manager, "pi", f"cli:user{i:03d}", "power_on")
        card = _custody_card(_page(cfg))
        [period] = card.find_all("data-period")
        assert len(period.find_all("data-actor")) == CUSTODY_MAX_ACTORS
        omitted = period.find("data-actors-omitted")
        assert omitted.attrs["data-actors-omitted"] == "3"
        assert "+3 more actors: see labctl custody pi --json" in " ".join(
            omitted.text().split()
        )


class TestSecondPrecision:
    def test_flagged_holder_released_to_the_second(self, env, clock):
        """A release stored before v16 (no fraction) still matches its
        holder."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "breaker")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        manager.db.execute(
            "UPDATE claims SET released_at = substr(released_at, 1, 19),"
            " acquired_at = substr(acquired_at, 1, 19)"
        )
        assert "." not in manager.db.execute_one("SELECT released_at FROM claims")[0]
        tree = parse(_page(cfg)).root
        [holder] = tree.by_id("custody").find_all("data-holder")
        assert "custody-holder-flagged" in holder.attrs["class"]
        flag = tree.by_id("last-release-nonfunctional")
        link = next(n for n in flag.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{holder.attrs['id']}"


class TestOneTimeForTheWholeCard:
    """The card and its badges are read at one ``now`` (and one snapshot),
    so a claim reaching its deadline while the page renders, or a release
    recorded just past its deadline, can't split them."""

    @staticmethod
    def _deadline_after_the_block(clock):
        """get_custody, then the clock moves 5 s: past a claim's deadline
        before custody_status reads."""
        original = ResourceManager.get_custody

        def late(self, *args, **kwargs):
            block = original(self, *args, **kwargs)
            clock.advance(5)
            return block

        return patch.object(ResourceManager, "get_custody", late)

    def _header_badges(self, tree):
        header = next(
            n for n in tree.walk() if "page-header" in n.attrs.get("class", "")
        )
        return {k: b.attrs["href"] for k, b in _badges(header).items()}

    def test_claim_running_out_meanwhile_is_not_a_no_statement(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A", seconds=60)
        clock.advance(58)
        with self._deadline_after_the_block(clock):
            tree = parse(_page(cfg)).root
        # Held at the page's time in both: no badge, no dangling link.
        assert self._header_badges(tree) == {}
        [holder] = tree.by_id("custody").find_all("data-holder")
        assert holder.attrs["data-ended"] == "active"
        assert tree.by_id("custody-no-statement") is None

    def test_not_functional_badge_not_relabelled(self, env, clock):
        """The last release said not functional; the next claim runs out
        meanwhile. The header keeps the not-functional badge alone, whose
        text is that release's."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B", seconds=60)
        clock.advance(58)
        with self._deadline_after_the_block(clock):
            tree = parse(_page(cfg)).root
        assert self._header_badges(tree) == {
            "not_functional": "#custody-not-functional"
        }
        for anchor in self._header_badges(tree).values():
            assert tree.by_id(anchor[1:]) is not None

    def test_flagged_holder_released_past_its_deadline(self, env, clock):
        """Released a millisecond after the deadline (the release's check
        and its UPDATE are apart): the holder ended at the deadline, and is
        still the flagged one."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        released = timeutil.from_db(
            manager.db.execute_one("SELECT released_at FROM claims")[0]
        )
        deadline = released - timedelta(milliseconds=1)
        manager.db.execute(
            "UPDATE claims SET expires_at = ?", (ResourceManager._fmt_ts(deadline),)
        )
        tree = parse(_page(cfg)).root
        [holder] = tree.by_id("custody").find_all("data-holder")
        assert holder.attrs["data-ended-at"] == timeutil.iso(deadline)
        assert holder.attrs["data-ended-at"] != timeutil.iso(released)
        assert "custody-holder-flagged" in holder.attrs["class"]
        assert holder in list(tree.by_id("custody-not-functional").ancestors())
        flag = tree.by_id("last-release-nonfunctional")
        link = next(n for n in flag.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{holder.attrs['id']}"


class TestNarrowScreenCss:
    CSS = (
        Path(__file__).resolve().parents[2] / "src/labctl/web/static/css/style.css"
    ).read_text()

    def _rule(self, selector, css=None):
        css = self.CSS if css is None else css
        match = re.search(
            r"(?:^|\}|,|\*/)\s*" + re.escape(selector) + r"\s*(?:,[^{]*)?\{([^}]*)\}",
            css,
        )
        assert match, selector
        return match.group(1)

    def test_long_text_wraps(self):
        assert "overflow-wrap: anywhere" in self._rule(".custody-text")
        assert "white-space: pre-wrap" in self._rule(".custody-text")
        assert "overflow-wrap: anywhere" in self._rule(".custody-id")

    def test_badge_row_wraps_and_names_dont_break(self):
        assert "flex-wrap: wrap" in self._rule(".badge-row")
        assert "flex-wrap: wrap" in self._rule(".sbc-header")
        name = self._rule(".sbc-name")
        # A long board name wraps (no "…").
        assert "overflow-wrap: anywhere" in name and "min-width: 0" in name
        assert "nowrap" not in name and "ellipsis" not in name
        row = self._rule(".sbc-custody-badges")
        assert "contain: inline-size" in row and "justify-content: flex-end" in row

    def test_custody_card_padding_is_the_cards(self):
        assert ".custody-card" not in "\n".join(
            re.findall(
                r"@media \(max-width: (?:768|900)px\) \{(.*?)\n\}", self.CSS, re.S
            )
        )
        assert "padding" not in self._rule(".custody-card")

    def test_narrow_rules(self):
        blocks = re.findall(
            r"@media \(max-width: (?:768|900)px\) \{(.*?)\n\}", self.CSS, re.S
        )
        narrow = "\n".join(blocks)
        assert ".custody-entry" not in self.CSS and ".custody-timeline" not in self.CSS
        assert "display: block" in self._rule(".custody-kv td", narrow)


class TestOldestGapAndLongNames:
    def test_oldest_gap_starts_at_the_window_start(self, env, clock):
        manager, cfg = env
        _act(manager, "pi", "cli:eve", "power_on")
        clock.advance(5)
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim("pi", "mcp-stdio:a")
        html = _page(cfg)
        assert "the start of the record" not in html
        card = _custody_card(html)
        [gap] = [p for p in card.find_all("data-period") if not p.attrs["data-from"]]
        caption = next(
            n for n in gap.walk() if "custody-meta" in n.attrs.get("class", "")
        ).text()
        horizon = timeutil.db_local(card.attrs["data-window-start"])
        assert caption.startswith(f"Outside any claim, {horizon} → ")
        assert "History incomplete before" in card.text()

    def test_long_agent_names_shortened(self, env, clock):
        manager, cfg = env
        name = "agent-" + "x" * 290 + "-end"
        _claim(manager, "mcp-stdio:a", name)
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        tree = parse(_page(cfg)).root
        [holder] = tree.by_id("custody").find_all("data-holder")
        assert holder.attrs["data-agent"] == name
        head = next(n for n in holder.walk() if n.tag == "strong")
        assert head.attrs["title"] == name
        assert len(head.text()) <= 64 and "\u2026" in head.text()
        assert head.text().endswith("-end")
        notice = tree.by_id("last-release-nonfunctional")
        named = next(n for n in notice.walk() if n.attrs.get("title") == name)
        assert named.text() == head.text()
        assert name not in notice.text()


class TestBoardAgeLongTextsAndStyles:
    def test_board_added_inside_the_window(self, env, clock):
        manager, cfg = env
        manager.create_sbc(name="fresh")
        added = timeutil.now() - timedelta(days=2)
        manager.db.execute(
            "UPDATE sbcs SET created_at = ? WHERE name = 'fresh'",
            (added.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        card = _custody_card(_page(cfg, "fresh"))
        [line] = card.find_all("data-custody-empty")
        when = timeutil.db_local(added.strftime("%Y-%m-%d %H:%M:%S"))
        assert line.text() == f"Nothing recorded since the board was added on {when}."
        _claim(manager, "mcp-stdio:a", "A", sbc="fresh")
        card = _custody_card(_page(cfg, "fresh"))
        assert card.find("data-history-incomplete") is None
        note = card.find("data-board-added")
        assert note.text() == f"Since the board was added on {when}."
        assert "custody-notice" in note.attrs["class"]

    def test_board_added_before_the_window(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        card = _custody_card(_page(cfg))
        assert card.find("data-board-added") is None
        assert (
            card.find("data-history-incomplete")
            .text()
            .startswith("History incomplete before ")
        )

    def test_board_without_created_at_keeps_the_note(self, env, clock):
        manager, cfg = env
        manager.db.execute("UPDATE sbcs SET created_at = 'garbage'")
        _claim(manager, "mcp-stdio:a", "A")
        card = _custody_card(_page(cfg))
        assert card.find("data-history-incomplete") is not None

    def _texts(self, n):
        return {
            "reason": "r" * n,
            "summary": "s" * n,
            "state": "f" * n,
            "change": "c" * n,
            "revert": "v" * n,
        }

    def _seed_texts(self, manager, clock, texts):
        manager.claim_sbc(
            sbc_name="pi",
            agent_name="A",
            session_id="mcp-stdio:a",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason=texts["reason"],
        )
        manager.record_change(
            "pi", "mcp-stdio:a", "boot", texts["change"], texts["revert"]
        )
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(
                summary=texts["summary"], functional_state=texts["state"]
            ),
        )

    def test_long_texts_collapsed(self, env, clock):
        manager, cfg = env
        texts = self._texts(301)
        self._seed_texts(manager, clock, texts)
        [holder] = _custody_card(_page(cfg)).find_all("data-holder")
        longs = holder.find_all("data-long-text")
        assert len(longs) == 5
        for node in longs:
            assert node.tag == "details"
            summary = next(n for n in node.children if n.tag == "summary")
            preview = next(
                n
                for n in summary.walk()
                if "custody-preview" in n.attrs.get("class", "")
            )
            more = next(
                n
                for n in summary.walk()
                if "custody-show-more" in n.attrs.get("class", "")
            )
            assert more.text() == "Show all"
            assert len(preview.text()) <= 300 and preview.text().endswith("…")
            # Open, the full text replaces the preview (CSS hides it): the
            # body is exactly the full text, once.
            [body] = [n for n in node.children if n.tag != "summary"]
            assert body.text() in texts.values()
            assert (
                "".join(n.text() for n in node.children if n.tag != "summary")
                == body.text()
            )
        # The data attributes still hold exactly the full text.
        change = holder.find("data-change")
        assert change.find("data-change-description").text() == texts["change"]
        assert change.find("data-change-revert").text() == texts["revert"]

    def test_short_texts_in_full(self, env, clock):
        manager, cfg = env
        texts = self._texts(300)
        self._seed_texts(manager, clock, texts)
        [holder] = _custody_card(_page(cfg)).find_all("data-holder")
        assert holder.find_all("data-long-text") == []
        for value in texts.values():
            assert value in holder.text()

    def test_footer_notice_spacing(self):
        css = (
            Path(__file__).parents[2] / "src/labctl/web/static/css/style.css"
        ).read_text()
        rule = re.search(
            r"([^{}]*\.custody-notice\[data-fingerprint-none\][^{}]*)\{([^}]*)\}",
            css,
        )
        assert rule and ".custody-fingerprint" in rule.group(1)
        assert "margin-top: 1rem" in rule.group(2)
        assert css.count(".custody-category {") == 1
        assert "var(--color-info)" in re.search(
            r"\.status-ended-active \{([^}]*)\}", css
        ).group(1)
        # The highlights use the alerts' tints.
        assert "rgba(251, 191, 36, 0.2)" in re.search(
            r"\.custody-holder-unstated \{([^}]*)\}", css
        ).group(1)
        assert "rgba(248, 113, 113, 0.2)" in re.search(
            r"\.custody-holder-flagged \{([^}]*)\}", css
        ).group(1)


class TestTableLayout:
    """The custody card is a history table: a row per holder with its
    details row under it (one <tbody> each), the actions outside claims
    as a thin row between holders."""

    def test_rows_columns_and_gaps(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        [table] = [n for n in card.children if n.tag == "table"]
        assert table.attrs["class"] == "detail-table history-table custody-table"
        thead = next(n for n in table.children if n.tag == "thead")
        assert [th.text() for th in thead.walk() if th.tag == "th"] == [
            "Holder",
            "Window",
            "Ended",
            "Functional",
            "Changes",
        ]
        groups = [n for n in table.children if n.tag == "tbody"]
        kinds = [
            "holder" if "data-holder" in g.attrs else g.attrs["class"] for g in groups
        ]
        # eve's last action (gap after C), C, B, the gap with eve's cycle
        # of pi2, A, and the gap before A.
        assert kinds == [
            "custody-gap",
            "holder",
            "holder",
            "custody-gap",
            "holder",
            "custody-gap",
        ]
        a = groups[4]
        row, details_row = [n for n in a.children if n.tag == "tr"]
        cells = [n for n in row.children if n.tag == "td"]
        assert [c.text().strip() for c in cells[2:]] == ["released", "no", "5"]
        assert cells[0].text().strip().startswith("A")
        [cell] = [n for n in details_row.children if n.tag == "td"]
        assert cell.attrs["colspan"] == "5"
        details = next(n for n in cell.children if n.tag == "details")
        # A's release is the flagged one: its details start open.
        assert "open" in details.attrs
        for gap in (groups[0], groups[3], groups[5]):
            [tr] = [n for n in gap.children if n.tag == "tr"]
            [td] = [n for n in tr.children if n.tag == "td"]
            assert td.attrs["colspan"] == "5" and td.find("data-period") is not None

    def test_anchors_land_on_the_holder_rows(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        tree = parse(_page(cfg)).root
        for anchor, agent in (
            ("custody-not-functional", "A"),
            ("custody-no-statement", "C"),
        ):
            node = tree.by_id(anchor)
            group = next(n for n in node.ancestors() if n.tag == "tbody")
            assert group.attrs["data-agent"] == agent
            # In the holder's own row, not its details.
            row = next(n for n in node.ancestors() if n.tag == "tr")
            assert row is [n for n in group.children if n.tag == "tr"][0]

    def test_earlier_holders_in_a_second_table(self, env, clock):
        manager, cfg = env
        _seed(manager, clock, holders=8)
        card = _custody_card(_page(cfg))
        earlier = next(
            n for n in card.walk() if "custody-earlier" in n.attrs.get("class", "")
        )
        [table] = [
            n
            for n in earlier.walk()
            if n.tag == "table" and "custody-table" in n.attrs.get("class", "")
        ]
        assert len(table.find_all("data-holder")) == 3
        assert len(card.find_all("data-holder")) == 8

    def test_styles_reuse_the_history_table(self):
        css = (
            Path(__file__).resolve().parents[2] / "src/labctl/web/static/css/style.css"
        ).read_text()
        assert ".history-table {" in css
        history = (
            Path(__file__).resolve().parents[2]
            / "src/labctl/web/templates/status_history.html"
        ).read_text()
        assert "<style>" not in history  # its rules moved to style.css
        custody = css.split("/* Custody on the SBC detail page")[1]
        for gone in (".custody-timeline", ".custody-entry", "#ddd", "#eee"):
            assert gone not in custody
        # The dark theme's table border colour, as .detail-table's.
        for rule in (
            r"\.custody-table > thead > tr > th \{([^}]*)\}",
            r"\.custody-table > tbody > tr > td \{([^}]*)\}",
        ):
            assert "var(--color-primary)" in re.search(rule, custody).group(1)
        # status_history keeps its look.
        assert "#ddd" in css.split("/* Custody on the SBC detail page")[0]


class TestTextPreview:
    def test_cut_at_the_limit_without_spaces(self):
        from labctl.core.custody import preview_text

        text = "word " * 14 + "x" * 400  # a space at ~70, then no more
        preview = preview_text(text, 300)
        assert len(preview) == 300 and preview.endswith("…")
        assert text.startswith(preview[:-1])

    def test_cut_at_a_late_space(self):
        from labctl.core.custody import preview_text

        text = "y" * 280 + " tail of the text " + "z" * 100
        preview = preview_text(text, 300)
        assert preview == "y" * 280 + " tail of the text…"
        assert preview_text("short", 300) == "short"
        assert preview_text(None, 300) is None

    def test_on_the_page(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        summary = "word " * 14 + "x" * 400
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(summary=summary)
        )
        [holder] = _custody_card(_page(cfg)).find_all("data-holder")
        preview = next(
            n for n in holder.walk() if "custody-preview" in n.attrs.get("class", "")
        )
        assert len(preview.text()) == 300


class TestMoreEndsAndEscapes:
    def test_session_lost_shown_with_its_badge(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:gone", "ghost")
        clock.advance(5)
        [ended] = manager.end_session_claims("mcp-stdio:gone")
        assert ended.agent_name == "ghost"
        tree = parse(_page(cfg)).root
        [holder] = tree.by_id("custody").find_all("data-holder")
        assert holder.attrs["data-ended"] == "session-lost"
        badge = next(
            n
            for n in holder.walk()
            if "status-ended-session-lost" in n.attrs.get("class", "")
        )
        assert badge.text() == "session-lost"
        assert "custody-holder-unstated" in holder.attrs["class"]
        assert "ended without a statement (session-lost)" in holder.text()
        dash = parse(_client(cfg).get("/").get_data(as_text=True)).root
        assert list(_badges(_card_of(dash, "pi"))) == ["no_statement"]

    def test_claims_disabled_no_quiet_ack_on_the_dashboard(self, tmp_path, clock):
        db, cfg = _write_config(tmp_path, enabled=False)
        manager = get_manager(db)
        manager.create_sbc(name="pi")
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        assert _card_of(tree, "pi").find_all("data-ack-required") == []
        assert "Ack required" not in _card_of(tree, "pi").text()

    def test_observed_attribute_escapes_quotes(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim("pi", "mcp-stdio:a")
        observed = {
            "power": {"state": "on'" + HOSTILE},
            "sdwire": {"name": "it's", "position": "host"},
            "image_flashed": {"image": "a'b" + HOSTILE, "sha256": None},
            "relays": [{"purpose": "'reset'", "state": "off"}],
        }
        manager.db.execute(
            "UPDATE claims SET release_observed = ?", (json.dumps(observed),)
        )
        html = _page(cfg)
        assert "<script>alert" not in html and "<img src=x" not in html
        [holder] = _custody_card(html).find_all("data-holder")
        assert json.loads(holder.attrs["data-observed"]) == observed
        # The attribute is single-quoted: tojson escapes every quote in it.
        raw = html[html.index("data-observed='") + len("data-observed='") :]
        assert raw.index("'") == raw.index("'>")


class TestBadgesKeepOneLine:
    """A badge in the custody table never breaks inside its text and
    never leaves its cell, from 901 px up (D019 decision 6): the badges
    don't wrap, and the badge columns have fixed widths sized for the
    longest badge, not a share of the table."""

    CSS = TestNarrowScreenCss.CSS

    def _rule(self, selector):
        found = re.search(re.escape(selector) + r" \{([^}]*)\}", self.CSS)
        assert found, selector
        return found.group(1)

    def test_table_badges_do_not_wrap(self):
        assert "white-space: nowrap" in self._rule(".custody-table .status-badge")

    def test_badge_columns_fit_the_longest_badge(self):
        # FORCE-RELEASED and UNKNOWN measured in headless Chrome: 10.5rem
        # and 7rem hold them with the cell padding; a percentage shrank
        # with the table and let them spill at 769-1100 px.
        for col, least in (("ended", 10.5), ("functional", 7.0), ("changes", 5.0)):
            width = re.search(r"width: ([\d.]+)rem", self._rule(f".custody-col-{col}"))
            assert width and float(width.group(1)) >= least, col

    def test_cut_ids_and_names_break_after_the_cut(self, env, clock):
        manager, cfg = env
        long_id = "slm-os-475:session-" + "7f3c9a1e2b4d4e0f8a6c5d3b2a190817"
        long_name = "agent " + "y" * 120
        clock.advance(1)
        manager.claim_sbc(
            sbc_name="pi",
            agent_name=long_name,
            session_id="s-cut",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="cut",
            custody_id=long_id,
        )
        html = _page(cfg)
        short_id = short_custody_id(long_id)
        head, tail = short_id.split("\u2026")
        assert f">{head}\u2026<wbr>{tail}</code>" in html
        name_head, name_tail = short_agent_name(long_name).split("\u2026")
        assert f">{name_head}\u2026<wbr>{name_tail}</strong>" in html


class TestStackedNarrowLayout:
    """Under 900 px each holder is a stacked block, a label per field,
    from the same markup (D019 decision 6); nothing scrolls sideways."""

    CSS = TestNarrowScreenCss.CSS

    def _narrow(self):
        # The custody table stacks below 900 px (a cut id's tail doesn't
        # fit the holder column under about 850 px).
        return "\n".join(
            re.findall(r"@media \(max-width: 900px\) \{(.*?)\n\}", self.CSS, re.S)
        )

    def test_css(self):
        narrow = self._narrow()
        stacked = re.search(
            r"\.custody-table,\s*\.custody-table > tbody,\s*"
            r"\.custody-table > tbody > tr,\s*\.custody-table > tbody > tr > td "
            r"\{([^}]*)\}",
            narrow,
        )
        assert stacked and "display: block" in stacked.group(1)
        head = re.search(r"\.custody-table > thead \{([^}]*)\}", narrow).group(1)
        assert "display: none" in head
        label = re.search(r"td\[data-label\]::before \{([^}]*)\}", narrow).group(1)
        assert "content: attr(data-label)" in label
        # No scrolling wrapper and no minimum width any more.
        assert ".custody-table-wrap" not in self.CSS
        assert "min-width" not in re.search(
            r"\n\.custody-table \{([^}]*)\}", self.CSS
        ).group(1)

    def test_same_widths_in_both_tables(self, env, clock):
        manager, cfg = env
        _seed(manager, clock, holders=8)
        card = _custody_card(_page(cfg))
        tables = [
            n
            for n in card.walk()
            if n.tag == "table" and "custody-table" in n.attrs.get("class", "")
        ]
        assert len(tables) == 2
        cols = [[c.attrs["class"] for c in t.walk() if c.tag == "col"] for t in tables]
        assert cols[0] == cols[1] and len(cols[0]) == 5
        assert "table-layout: fixed" in re.search(
            r"\n\.custody-table \{([^}]*)\}", self.CSS
        ).group(1)

    def test_every_main_cell_has_its_label(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        for holder in card.find_all("data-holder"):
            row = next(n for n in holder.children if n.tag == "tr")
            cells = [n for n in row.children if n.tag == "td"]
            assert [c.attrs.get("data-label") for c in cells] == [
                "Holder",
                "Window",
                "Ended",
                "Functional",
                "Changes",
            ]

    def test_names_are_the_server_cut_without_css_clipping(self):
        """The server cuts long names and ids in the middle; CSS lets the
        cut text wrap, and clips nothing."""
        for selector in (".custody-name", ".custody-id"):
            for match in re.finditer(
                r"(?:^|\}|\*/)\s*([^{}]*" + re.escape(selector) + r"[^{}]*)\{([^}]*)\}",
                self.CSS,
            ):
                body = match.group(2)
                for decl in ("text-overflow", "overflow: hidden", "max-width"):
                    assert decl not in body, (match.group(1), decl)
        assert "overflow-wrap: anywhere" in TestNarrowScreenCss()._rule(".custody-name")

    def test_main_row_cells_never_break_words(self, env, clock):
        manager, cfg = env
        hostile = "X" * 400
        _claim(manager, "mcp-stdio:a", hostile)
        manager.force_release_claim("pi", "stuck")
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B", seconds=60)
        clock.advance(400)
        [b, a] = _custody_card(_page(cfg)).find_all("data-holder")
        row = next(n for n in a.children if n.tag == "tr")
        assert row.attrs["class"] == "custody-row"
        # The visible name is the server's middle cut (it wraps); the full
        # text is its title.
        name = next(n for n in row.walk() if n.tag == "strong")
        assert name.attrs["class"] == "custody-name"
        assert name.attrs["title"] == hostile
        assert name.text() == short_agent_name(hostile)
        assert len(name.text()) <= 64 and "…" in name.text()
        # The window's two times, each kept whole.
        times = [n for n in row.walk() if n.attrs.get("class") == "custody-time"]
        assert [t.text() for t in times][1] != "now"
        assert len(times) == 2
        ended = [
            n.text()
            for h in (a, b)
            for n in h.walk()
            if "status-ended-" in n.attrs.get("class", "")
        ]
        assert ended == ["force-released", "expired"]


class TestHistoryNote:
    """D019 decision 1: one note per case; nothing recorded wins, then a
    board added inside the window, else "History incomplete"."""

    def _fresh(self, manager):
        manager.create_sbc(name="fresh")
        added = timeutil.now() - timedelta(days=2)
        manager.db.execute(
            "UPDATE sbcs SET created_at = ? WHERE name = 'fresh'",
            (added.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        return timeutil.db_local(added.strftime("%Y-%m-%d %H:%M:%S"))

    def _notes(self, card):
        return [
            k
            for k in (
                "data-custody-empty",
                "data-board-added",
                "data-history-incomplete",
            )
            if card.find(k) is not None
        ]

    def test_nothing_recorded_added_inside_the_window(self, env):
        manager, cfg = env
        when = self._fresh(manager)
        card = _custody_card(_page(cfg, "fresh"))
        assert self._notes(card) == ["data-custody-empty"]
        assert card.find("data-custody-empty").text() == (
            f"Nothing recorded since the board was added on {when}."
        )
        assert not [n for n in card.walk() if n.tag in ("table", "th")]

    def test_nothing_recorded_added_before_the_window(self, env):
        manager, cfg = env
        card = _custody_card(_page(cfg))
        assert self._notes(card) == ["data-custody-empty"]
        text = card.find("data-custody-empty").text()
        assert text.startswith("Nothing recorded since ")
        assert text.endswith("(labctl keeps no older custody history).")
        assert not [n for n in card.walk() if n.tag in ("table", "th")]

    def test_added_inside_the_window(self, env, clock):
        manager, cfg = env
        when = self._fresh(manager)
        _claim(manager, "mcp-stdio:a", "A", sbc="fresh")
        card = _custody_card(_page(cfg, "fresh"))
        assert self._notes(card) == ["data-board-added"]
        assert card.find("data-board-added").text() == (
            f"Since the board was added on {when}."
        )

    def test_history_incomplete(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A")
        card = _custody_card(_page(cfg))
        assert self._notes(card) == ["data-history-incomplete"]

    def test_actions_without_holders_have_no_table(self, env, clock):
        """Actions but no holder: the note, "No holders since …" and the
        actions, with no bare table headers."""
        manager, cfg = env
        _act(manager, "pi", "cli:eve", "power_on")
        card = _custody_card(_page(cfg))
        assert self._notes(card) == ["data-history-incomplete"]
        line = card.find("data-custody-no-holders")
        assert line.text().startswith("No holders since ")
        assert not [n for n in card.walk() if n.tag in ("table", "th")]
        assert card.find("data-period") is not None


class TestTopAlertSaysWhatIsBroken:
    def test_no_statement_with_the_holder_shown(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A", seconds=60)
        clock.advance(400)
        tree = parse(_page(cfg)).root
        alert = tree.by_id("custody-alert")
        assert alert.attrs["class"] == "alert alert-warning custody-alert"
        line = alert.find("data-custody-warning")
        text = " ".join(line.text().split())
        assert text.startswith("No statement: last holder A ended without a")
        assert "(expired)" in text
        [holder] = tree.by_id("custody").find_all("data-holder")
        link = next(n for n in line.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{holder.attrs['id']}"
        assert tree.by_id("last-release-nonfunctional") is None

    def test_both_lines_and_the_ack(self, env, clock):
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(functional="no", functional_state="no boot"),
        )
        clock.advance(5)
        _claim(manager, "mcp-stdio:b", "B", seconds=60, acknowledge_nonfunctional=True)
        clock.advance(400)
        tree = parse(_page(cfg)).root
        alert = tree.by_id("last-release-nonfunctional")
        assert alert.attrs["class"] == "alert alert-error custody-alert"
        text = " ".join(alert.text().split())
        assert ": no boot. See it in custody" in text
        assert "No statement: last holder B ended without a statement" in text
        assert "Claiming: requires an acknowledgement" in text


class TestOneMarker:
    def test_css(self):
        css = TestNarrowScreenCss()
        assert "list-style: none" in css._rule(".custody-changes")
        assert "border-left" in css._rule(".custody-change")
        assert "list-style: none" in css._rule(".custody-show-all > summary")
        assert "display: none" in css._rule(
            ".custody-show-all > summary::-webkit-details-marker"
        )
