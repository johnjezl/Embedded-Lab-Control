"""Custody phase 3 (#87, spec #84): the dashboard's custody timeline and
badges.

The SBC detail page's "Custody" card shows the board's history over the
window labctl keeps: ResourceManager.get_custody with no identity, in
full. Its holders, declared changes and action counts must equal
``labctl custody <sbc> --since <window start> --custody-id <an id with no
claim> --json`` for the same window. The page is parsed (its data-*
attributes), not substring-matched.
"""

import json
from datetime import timedelta
from html.parser import HTMLParser
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core import audit
from labctl.core.config import load_config
from labctl.core.custody import CUSTODY_RECORDED_ONLY, short_custody_id
from labctl.core.manager import ResourceManager, get_manager
from labctl.core.models import PlugType, ReleaseStatement
from labctl.web.app import create_app
from tests.integration.test_custody_surfaces import _write_config
from tests.integration.test_web_claim_enforcement import _login, _make

NOBODY = "nobody-with-no-claims"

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
    return manager, cfg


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


def _window_start(periods, block):
    """The page's periods, a ``from`` at the start of the record (null:
    the page has no baseline, the window starts at the horizon) as the
    CLI's block has it: from its ``--since``, its baseline."""
    return [
        {**p, "from": block["baseline"]} if p["from"] is None else p for p in periods
    ]


def _cli_block(cfg, since):
    result = CliRunner().invoke(
        main,
        [
            "-c",
            str(cfg),
            "custody",
            "pi",
            "--since",
            since,
            "--custody-id",
            NOBODY,
            "--json",
        ],
    )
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
        since = card.attrs["data-window-start"]
        block = _cli_block(cfg, since)

        assert _holders(card) == _block_holders(block)
        assert len(block["holders_since"]) == holders
        # Every period, as the CLI's JSON places it, and the totals.
        assert _window_start(_periods(card), block) == block["actions_by_period"]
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
        since = card.attrs["data-window-start"]
        rest = (
            _client(cfg)
            .get(
                "/api/claims/pi/custody",
                query_string={"custody_id": NOBODY, "since": since},
            )
            .get_json()
        )
        assert _holders(card) == _block_holders(rest)
        assert _window_start(_periods(card), rest) == rest["actions_by_period"]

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
        assert "new kernel" in a and "no network" in a and "functional: no" in a
        assert by_agent["A"].attrs["data-functional"] == "no"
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
        assert "Claims are disabled: actions only." in card.text()
        # The holder recorded before is still shown, and the actions.
        assert [h.attrs["data-agent"] for h in card.find_all("data-holder")] == ["A"]
        assert [a.attrs["data-actor"] for a in card.find_all("data-actor")] == [
            "cli:eve"
        ]

    def test_claims_disabled_actions_only(self, tmp_path, clock):
        db, cfg = _write_config(tmp_path, enabled=False)
        manager = get_manager(db)
        manager.create_sbc(name="pi")
        _act(manager, "pi", "cli:eve", "power_on")
        card = _custody_card(_page(cfg))
        assert "Claims are disabled: actions only." in card.text()
        assert card.find_all("data-holder") == []
        assert [p["actions"] for p in _periods(card)] == [
            [{"actor": "cli:eve", "counts": {"power_on": 1}}]
        ]

    def test_warning_line(self, env, clock):
        manager, cfg = env
        _seed(manager, clock)
        card = _custody_card(_page(cfg))
        warning = card.find("data-custody-warning")
        assert warning.text() == (
            "Warning: last holder C ended without a statement (expired); "
            "state unknown"
        )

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
        in_details = [
            c
            for c in a.find_all("data-change")
            if any(n.tag == "details" for n in c.ancestors())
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
        fp = next(
            n for n in card.walk() if "custody-fingerprint" in n.attrs.get("class", "")
        )
        assert fp.tag == "details"
        summary = next(n for n in fp.children if n.tag == "summary")
        assert summary.text() == "Last fingerprint · 2 keys"
        rows = {
            r.attrs["data-fingerprint-key"]: [c.text() for c in r.children]
            for r in fp.find_all("data-fingerprint-key")
        }
        assert rows == {
            "uname -r": ["uname -r", "6.7.0"],
            "esp_sha": ["esp_sha", "abc"],
        }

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


class TestNotFunctionalHeader:
    def test_folded_into_the_card_and_highlighted(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "breaker", custody="task-a")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(functional="no", functional_state="dead"),
        )
        tree = parse(_page(cfg)).root
        card = tree.by_id("custody")
        flag = tree.by_id("last-release-nonfunctional")
        assert flag is not None and card in list(flag.ancestors())
        text = " ".join(flag.text().split())
        assert "Last released not functional by breaker" in text
        assert "no acknowledgement required" in text
        # Highlighted in the timeline, linked; its state is there, not in
        # the header.
        [holder] = card.find_all("data-holder")
        assert "custody-holder-flagged" in holder.attrs["class"]
        link = next(n for n in flag.walk() if n.tag == "a")
        assert link.attrs["href"] == f"#{holder.attrs['id']}"
        assert "dead" not in flag.text() and "dead" in holder.text()
        # The warning line isn't repeated: the header says it.
        assert card.find("data-custody-warning") is None

    def test_ack_required_line(self, env, clock):
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)
        _claim(manager, "mcp-stdio:a", "breaker")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        flag = parse(_page(cfg)).root.by_id("last-release-nonfunctional")
        assert "requires an acknowledgement" in flag.text()

    def test_older_than_the_window_still_stated(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "breaker", custody="task-a")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(functional="no", functional_state="dead"),
        )
        clock.advance(timedelta(days=31).total_seconds())
        tree = parse(_page(cfg)).root
        card = tree.by_id("custody")
        assert card.find_all("data-holder") == []
        flag = tree.by_id("last-release-nonfunctional")
        text = " ".join(flag.text().split())
        assert "breaker" in text and "task-a" in text and "dead" in text

    def test_flagged_holder_in_the_earlier_holders(self, env, clock):
        """When the release is among the collapsed holders, the header
        states it in full."""
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "breaker")
        clock.advance(5)
        manager.release_claim(
            "pi",
            "mcp-stdio:a",
            statement=ReleaseStatement(functional="no", functional_state="dead"),
        )
        for i in range(5):
            clock.advance(5)
            _claim(manager, f"mcp-stdio:{i}", f"lost{i}")
            manager.force_release_claim("pi", "stuck")
        tree = parse(_page(cfg)).root
        flag = tree.by_id("last-release-nonfunctional")
        assert "dead" in flag.text()
        flagged = [
            h
            for h in tree.by_id("custody").find_all("data-holder")
            if "custody-holder-flagged" in h.attrs["class"]
        ]
        assert [h.attrs["data-agent"] for h in flagged] == ["breaker"]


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
            "last holder A released it as not functional: dead"
        )
        assert pi["not_functional"].attrs["href"] == "/sbc/pi#custody"
        assert _badges(_card_of(tree, "pi2")) == {}

        detail = parse(_page(cfg)).root
        header = next(
            n for n in detail.walk() if "page-header" in n.attrs.get("class", "")
        )
        [badge] = _badges(header).values()
        assert badge.attrs["href"] == "#custody"
        assert badge.attrs["title"] == pi["not_functional"].attrs["title"]

    def test_no_statement(self, env, clock):
        manager, cfg = env
        _claim(manager, "mcp-stdio:a", "A", seconds=60)
        clock.advance(120)  # expired, unswept
        tree = parse(_client(cfg).get("/").get_data(as_text=True)).root
        badges = _badges(_card_of(tree, "pi"))
        assert list(badges) == ["no_statement"]
        assert badges["no_statement"].text() == "No statement"
        # The timeline's warning is the same text.
        card = _custody_card(_page(cfg))
        assert card.find("data-custody-warning").text() == (
            "Warning: " + badges["no_statement"].attrs["title"]
        )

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
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("pi").id, custody_ack_required=True)

        def indicator(page):
            tree = parse(_client(cfg).get(page).get_data(as_text=True)).root
            scope = _card_of(tree, "pi") if page == "/" else tree
            found = scope.find_all("data-ack-required")
            return [n.attrs["data-ack-required"] for n in found]

        assert indicator("/") == ["set"]
        assert indicator("/sbc/pi") == ["set"]
        _claim(manager, "mcp-stdio:a", "A")
        clock.advance(5)
        manager.release_claim(
            "pi", "mcp-stdio:a", statement=ReleaseStatement(functional="no")
        )
        assert indicator("/") == ["pending"]
        assert indicator("/sbc/pi") == ["pending"]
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
