"""Tests for the custody models (#84): validate_custody_id,
normalize_custody_key and ReleaseStatement (labctl.core.models)."""

import pytest

from labctl.core.models import (
    Claim,
    ClaimActor,
    InvalidCustodyIdError,
    InvalidReleaseStatementError,
    ReleaseStatement,
    cli_session_id,
    custody_key,
    normalize_custody_key,
    validate_custody_id,
)


class TestValidateCustodyId:
    @pytest.mark.parametrize("value", [None, "", "   ", "\t\n"])
    def test_none_or_blank_means_default(self, value):
        assert validate_custody_id(value) is None

    def test_stripped(self):
        assert validate_custody_id("  task-42 ") == "task-42"

    def test_128_characters_boundary(self):
        assert validate_custody_id("x" * 128) == "x" * 128
        assert validate_custody_id("é" * 128) == "é" * 128  # characters, not bytes
        with pytest.raises(InvalidCustodyIdError, match="129 characters"):
            validate_custody_id("x" * 129)

    @pytest.mark.parametrize("value", [42, 1.5, True, ["a"], {"a": 1}, b"abc"])
    def test_not_a_string(self, value):
        with pytest.raises(InvalidCustodyIdError, match="must be a string"):
            validate_custody_id(value)

    @pytest.mark.parametrize("ch", ["\x07", "\x1b", "​", "‮", "\x7f"])
    def test_control_and_invisible_characters(self, ch):
        with pytest.raises(InvalidCustodyIdError, match="U\\+"):
            validate_custody_id(f"task{ch}42")

    def test_is_a_value_error(self):
        assert issubclass(InvalidCustodyIdError, ValueError)

    @pytest.mark.parametrize(
        "ch", ["\u2028", "\u2029", "\u00a0", "\u3000", "\u2009", "\u3164"]
    )
    def test_invisible_or_line_breaking_custody_id_refused(self, ch):
        with pytest.raises(InvalidCustodyIdError, match="U\\+"):
            validate_custody_id(f"task{ch}1")
        # A derived id or a lookup key is escaped instead.
        assert normalize_custody_key(f"task{ch}1") == (f"task<U+{ord(ch):04X}>1")

    def test_plain_space_inside_an_id_allowed(self):
        assert validate_custody_id(" task 1 ") == "task 1"
        assert custody_key("task 1") == "task 1"


class TestReleaseStatementValidation:
    @pytest.mark.parametrize("key", [" a", "a ", "\ta", "a\n"])
    def test_fingerprint_key_with_surrounding_whitespace_refused(self, key):
        """ " a" and "a" would read as one key but compare as two."""
        assert ReleaseStatement(fingerprint={"a": "1"}).fingerprint == {"a": "1"}
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(fingerprint={key: "1"})
        assert exc.value.field == "fingerprint"
        assert "leading or trailing whitespace" in str(exc.value)
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"a": "1", key: "2"})

    def test_fingerprint_key_with_inner_space_kept(self):
        assert ReleaseStatement(fingerprint={"boot order": "1"}).fingerprint == {
            "boot order": "1"
        }

    def test_defaults(self):
        s = ReleaseStatement()
        assert (s.summary, s.functional_state, s.functional, s.fingerprint) == (
            None,
            None,
            "unknown",
            None,
        )

    @pytest.mark.parametrize(
        "field, limit", [("summary", 2048), ("functional_state", 1024)]
    )
    def test_text_limits_in_bytes(self, field, limit):
        assert getattr(ReleaseStatement(**{field: "a" * limit}), field) == "a" * limit
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(**{field: "a" * (limit + 1)})
        assert exc.value.field == field
        assert f"{limit + 1} bytes" in str(exc.value)
        assert f"limit is {limit} bytes" in str(exc.value)
        # Multibyte: é is two bytes, so limit/2 of them is exactly the limit.
        ReleaseStatement(**{field: "é" * (limit // 2)})
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(**{field: "é" * (limit // 2) + "a"})
        # A four-byte character one past the limit.
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(**{field: "a" * (limit - 3) + "😀"})
        ReleaseStatement(**{field: "a" * (limit - 4) + "😀"})

    @pytest.mark.parametrize("field", ["summary", "functional_state"])
    def test_text_blank_is_none_and_type_checked(self, field):
        assert getattr(ReleaseStatement(**{field: "  \n "}), field) is None
        assert getattr(ReleaseStatement(**{field: "  x "}), field) == "x"
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(**{field: 5})
        assert exc.value.field == field

    @pytest.mark.parametrize(
        "value, expected",
        [
            (None, "unknown"),
            ("yes", "yes"),
            ("NO", "no"),
            ("  Unknown \n", "unknown"),
            ("Yes", "yes"),
        ],
    )
    def test_functional_accepted(self, value, expected):
        assert ReleaseStatement(functional=value).functional == expected

    @pytest.mark.parametrize("value", ["maybe", "", "y", "true", True, 1, ["yes"]])
    def test_functional_refused(self, value):
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(functional=value)
        assert exc.value.field == "functional"

    def test_fingerprint_key_count(self):
        ok = {f"k{i}": "v" for i in range(32)}
        assert ReleaseStatement(fingerprint=ok).fingerprint == ok
        with pytest.raises(InvalidReleaseStatementError, match="33 keys"):
            ReleaseStatement(fingerprint={f"k{i}": "v" for i in range(33)})

    def test_fingerprint_size_in_bytes(self):
        # {"k":"<v>"} is 8 bytes of JSON around the value.
        ReleaseStatement(fingerprint={"k": "a" * 2040})
        with pytest.raises(InvalidReleaseStatementError, match="2049 bytes"):
            ReleaseStatement(fingerprint={"k": "a" * 2041})
        # Non-ASCII counts as UTF-8, not as \\u escapes.
        ReleaseStatement(fingerprint={"k": "é" * 1020})
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"k": "é" * 1020 + "a"})

    @pytest.mark.parametrize("value", [1, 1.5, True, None, ["a"], {"a": "b"}])
    def test_fingerprint_values_must_be_strings(self, value):
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(fingerprint={"k": value})
        assert exc.value.field == "fingerprint"

    @pytest.mark.parametrize("key", ["", "  ", 1, None])
    def test_fingerprint_keys_must_be_non_empty_strings(self, key):
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={key: "v"})

    @pytest.mark.parametrize("value", ["k=v", ["k", "v"], 5])
    def test_fingerprint_must_be_an_object(self, value):
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint=value)

    def test_empty_fingerprint_is_none(self):
        assert ReleaseStatement(fingerprint={}).fingerprint is None

    def test_is_a_value_error(self):
        assert issubclass(InvalidReleaseStatementError, ValueError)

    def test_fingerprint_size_counts_escapes(self):
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"k": '"' * 1100})

    @pytest.mark.parametrize(
        "field, limit", [("summary", 2048), ("functional_state", 1024)]
    )
    def test_three_byte_characters(self, field, limit):
        ReleaseStatement(**{field: "€" * (limit // 3)})
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(**{field: "€" * (limit // 3 + 1)})

    def test_whitespace_stripped_before_measuring(self):
        statement = ReleaseStatement(summary="   " + "a" * 2048 + "\n\n")
        assert len(statement.summary) == 2048

    @pytest.mark.parametrize("ch, n", [("😀", 512), ("é", 1024), ("a", 2048)])
    def test_summary_byte_boundary(self, ch, n):
        assert ReleaseStatement(summary=ch * n).summary == ch * n
        with pytest.raises(InvalidReleaseStatementError) as e:
            ReleaseStatement(summary=ch * n + "a")
        assert e.value.field == "summary"

    def test_fingerprint_bytes_multibyte_boundary(self):
        v = "é" * ((2048 - 8) // 2)  # {"k":"<v>"}: 8 bytes besides v
        assert ReleaseStatement(fingerprint={"k": v}).fingerprint == {"k": v}
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"k": v + "a"})


class TestClaimActorHolds:
    """Whether activity recorded as an actor was made by a claim's holder:
    ClaimActor.for_activity, then holds (the claim checks' own rule, which
    custody's unattributed applies through the same keys)."""

    @staticmethod
    def _holds(actor, claim):
        return ClaimActor.for_activity(actor).holds(claim)

    def _c(self, session, kind, owner=None):
        return Claim(session_id=session, session_kind=kind, owner=owner)

    def test_mcp_stdio(self):
        claim = self._c("mcp-stdio:1-1", "mcp-stdio")
        assert self._holds("mcp-stdio:1-1", claim)
        assert not self._holds("mcp-stdio:1-2", claim)

    def test_mcp_http_session_and_owner(self):
        claim = self._c("mcp-http:1-1:alice", "mcp-http", owner="alice")
        assert self._holds("mcp-http:1-1:alice", claim)
        assert self._holds("mcp-http:2-2:alice", claim)
        assert self._holds("api:alice", claim)
        assert self._holds("web:alice", claim)
        assert not self._holds("mcp-http:2-2:bob", claim)
        assert not self._holds("cli:alice", claim)  # CLI has no owner

    def test_mcp_http_unauthenticated(self):
        claim = self._c("mcp-http:1-1", "mcp-http")
        assert self._holds("mcp-http:1-1", claim)
        assert not self._holds("mcp-http:2-2", claim)
        assert not self._holds("api:anonymous", claim)

    def test_rest_owned(self):
        claim = self._c("web:alice", "web", owner="alice")
        assert self._holds("api:alice", claim)
        assert self._holds("web:alice", claim)
        assert self._holds("mcp-http:3-3:alice", claim)
        assert not self._holds("api:bob", claim)

    def test_rest_unauthenticated(self):
        claim = self._c("web:anonymous", "web")
        assert self._holds("api:anonymous", claim)
        assert not self._holds("mcp-http:1-1:anonymous", claim)

    def test_cli(self):
        claim = self._c(cli_session_id("john"), "cli")
        assert self._holds("cli:john", claim)
        assert not self._holds("cli:jo", claim)
        assert not self._holds("cli:john@lab", claim)
        assert not self._holds("api:john", claim)

    @pytest.mark.parametrize("actor", ["internal", "system", "daemon:x"])
    def test_others(self, actor):
        assert not self._holds(actor, self._c(cli_session_id("john"), "cli"))
