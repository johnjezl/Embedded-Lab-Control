"""Named keys for serial consoles, as the bytes a terminal sends.

Tool arguments are text written by a model, which can't reliably carry
raw control characters (an ESC is dropped before it reaches the server),
so MCP clients name keys instead (issue #33). Encodings are xterm's,
except Backspace (0x08, which U-Boot and EDK2 take as backspace; Linux
ttys usually erase with 0x7F). None has been checked on real firmware.
Function keys vary by terminal type (EDK2 VT100+ uses ESC 1..ESC 0,
ESC ! and ESC @ for F1-F12); callers can send those as raw hex.
"""

from __future__ import annotations

_NAMED = {
    "esc": b"\x1b",
    "enter": b"\r",
    "tab": b"\t",
    "space": b" ",
    "backspace": b"\x08",
    "up": b"\x1b[A",
    "down": b"\x1b[B",
    "right": b"\x1b[C",
    "left": b"\x1b[D",
    "home": b"\x1b[H",
    "end": b"\x1b[F",
    "insert": b"\x1b[2~",
    "delete": b"\x1b[3~",
    "pgup": b"\x1b[5~",
    "pgdn": b"\x1b[6~",
    "f1": b"\x1bOP",
    "f2": b"\x1bOQ",
    "f3": b"\x1bOR",
    "f4": b"\x1bOS",
    "f5": b"\x1b[15~",
    "f6": b"\x1b[17~",
    "f7": b"\x1b[18~",
    "f8": b"\x1b[19~",
    "f9": b"\x1b[20~",
    "f10": b"\x1b[21~",
    "f11": b"\x1b[23~",
    "f12": b"\x1b[24~",
}
_ALIASES = {
    "escape": "esc",
    "return": "enter",
    "pageup": "pgup",
    "pagedown": "pgdn",
    "page up": "pgup",
    "page down": "pgdn",
    "del": "delete",
    "ins": "insert",
}

KEY_NAMES = (
    "ESC, Enter, Tab, Space, Backspace (0x08), Up, Down, Left, Right, "
    "Home, End, Insert, Delete, PgUp, PgDn, F1-F12, Ctrl-A..Ctrl-Z "
    "(0x01-0x1A; also written Ctrl+C or ^C)"
)
_CTRL_PREFIXES = ("ctrl-", "ctrl+", "control-", "control+", "^")


def encode_key(name: str) -> bytes:
    """The bytes for key ``name`` (case-insensitive); ValueError if unknown."""
    key = name.strip().lower() if isinstance(name, str) else ""
    key = _ALIASES.get(key, key)
    if key in _NAMED:
        return _NAMED[key]
    for prefix in _CTRL_PREFIXES:
        if key.startswith(prefix):
            letter = key[len(prefix) :]
            if len(letter) == 1 and "a" <= letter <= "z":
                return bytes([ord(letter) - ord("a") + 1])
    raise ValueError(f"unknown key {name!r}; known keys: {KEY_NAMES}")


def encode_keys(names: list[str]) -> list[bytes]:
    """The bytes for each of a sequence of key names, in order."""
    return [encode_key(n) for n in names]


def decode_hex(text: str) -> bytes:
    """Bytes from hex text, e.g. "1b5b32337e" or "1b 5b 32"; ValueError if
    malformed."""
    try:
        return bytes.fromhex(text)
    except (TypeError, ValueError):
        raise ValueError(
            f"data_hex must be pairs of hex digits (spaces allowed): {text!r}"
        ) from None


def send_parts(
    data: str, newline: bool | None, keys: list[str] | None, data_hex: str | None
) -> list[bytes]:
    """The parts serial_send writes (one per named key, with a short pause
    between them); ValueError for bad keys or hex."""
    if data_hex is not None:
        if data or keys:
            raise ValueError("data_hex can't be combined with data or keys")
        parts = [decode_hex(data_hex)]
    else:
        parts = ([data.encode("utf-8")] if data else []) + encode_keys(keys or [])
    text_only = data_hex is None and keys is None
    if newline is None:
        newline = text_only
    parts = [p for p in parts if p]
    if newline:
        if parts and text_only:
            parts[-1] += b"\r\n"  # text and its line end in one write
        else:
            parts.append(b"\r\n")
    return parts
