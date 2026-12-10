"""Minimal parser for Structured Field Values (RFC 9651) Dictionaries.

Only parsing is implemented (no serialization). The parser follows the
algorithms in RFC 9651 Section 4.2 and raises :class:`SFVParseError` on any
input that the RFC says MUST fail. The AI preference vocabulary
(draft-ietf-aipref-vocab) uses a Dictionary to carry ``label=y|n`` pairs.
"""

from __future__ import annotations

import base64
import string
from dataclasses import dataclass, field
from decimal import Decimal

__all__ = [
    "SFVParseError",
    "Token",
    "DisplayString",
    "Date",
    "Item",
    "InnerList",
    "parse_dictionary",
]

_LCALPHA = string.ascii_lowercase
_ALPHA = string.ascii_letters
_DIGIT = string.digits
_KEY_CHARS = set(_LCALPHA + _DIGIT + "_-.*")
_TCHAR = set("!#$%&'*+-.^_`|~" + _DIGIT + _ALPHA)
_TOKEN_CHARS = _TCHAR | {":", "/"}
_B64_CHARS = set(string.ascii_letters + _DIGIT + "+/=")


class SFVParseError(ValueError):
    """Raised when input is not a valid Structured Field Value."""


class Token(str):
    """An sf-token. Subclass of ``str`` so it compares equal to plain strings."""

    def __repr__(self) -> str:
        return f"Token({str.__repr__(self)})"


class DisplayString(str):
    """An sf-displaystring (RFC 9651 Section 3.3.8)."""


@dataclass(frozen=True)
class Date:
    """An sf-date (RFC 9651 Section 3.3.7), seconds since the epoch."""

    seconds: int


BareItem = int | Decimal | str | Token | bytes | bool | Date | DisplayString
Params = dict[str, BareItem]


@dataclass
class Item:
    """A bare item with its parameters."""

    value: BareItem
    params: Params = field(default_factory=dict)


@dataclass
class InnerList:
    """An inner list of items with its parameters."""

    items: list[Item]
    params: Params = field(default_factory=dict)


Member = Item | InnerList


class _Parser:
    def __init__(self, data: str) -> None:
        self.s = data
        self.i = 0

    # -- helpers -----------------------------------------------------------
    def peek(self) -> str:
        return self.s[self.i] if self.i < len(self.s) else ""

    def eof(self) -> bool:
        return self.i >= len(self.s)

    def take(self) -> str:
        c = self.peek()
        self.i += 1
        return c

    def skip_sp(self) -> None:
        while self.peek() == " ":
            self.i += 1

    def skip_ows(self) -> None:
        while self.peek() in (" ", "\t") and not self.eof():
            self.i += 1

    def fail(self, msg: str) -> SFVParseError:
        return SFVParseError(f"{msg} at offset {self.i}")

    # -- RFC 9651 4.2.2 ----------------------------------------------------
    def dictionary(self) -> dict[str, Member]:
        out: dict[str, Member] = {}
        while not self.eof():
            key = self.key()
            member: Member
            if self.peek() == "=":
                self.i += 1
                member = self.item_or_inner_list()
            else:
                member = Item(True, self.parameters())
            # Later duplicates overwrite earlier ones (RFC 9651 4.2.2).
            out.pop(key, None)
            out[key] = member
            self.skip_ows()
            if self.eof():
                return out
            if self.take() != ",":
                raise self.fail("expected ','")
            self.skip_ows()
            if self.eof():
                raise self.fail("trailing ','")
        return out

    def item_or_inner_list(self) -> Member:
        if self.peek() == "(":
            return self.inner_list()
        return self.item()

    def inner_list(self) -> InnerList:
        if self.take() != "(":
            raise self.fail("expected '('")
        items: list[Item] = []
        while not self.eof():
            self.skip_sp()
            if self.peek() == ")":
                self.i += 1
                return InnerList(items, self.parameters())
            items.append(self.item())
            if self.peek() not in (" ", ")"):
                raise self.fail("expected SP or ')' in inner list")
        raise self.fail("unterminated inner list")

    def item(self) -> Item:
        value = self.bare_item()
        return Item(value, self.parameters())

    def bare_item(self) -> BareItem:
        c = self.peek()
        if c == "-" or (c and c in _DIGIT):
            return self.number()
        if c == '"':
            return self.string()
        if c == "*" or (c and c in _ALPHA):
            return self.token()
        if c == ":":
            return self.byte_sequence()
        if c == "?":
            return self.boolean()
        if c == "@":
            self.i += 1
            n = self.number()
            if not isinstance(n, int):
                raise self.fail("date must be an integer")
            return Date(n)
        if c == "%":
            return self.display_string()
        raise self.fail("unrecognized bare item")

    def parameters(self) -> Params:
        params: Params = {}
        while self.peek() == ";":
            self.i += 1
            self.skip_sp()
            key = self.key()
            value: BareItem = True
            if self.peek() == "=":
                self.i += 1
                value = self.bare_item()
            params.pop(key, None)
            params[key] = value
        return params

    def key(self) -> str:
        c = self.peek()
        if not c or (c not in _LCALPHA and c != "*"):
            raise self.fail("key must start with lcalpha or '*'")
        start = self.i
        while not self.eof() and self.peek() in _KEY_CHARS:
            self.i += 1
        return self.s[start : self.i]

    def number(self) -> int | Decimal:
        sign = 1
        if self.peek() == "-":
            self.i += 1
            sign = -1
        if not self.peek() or self.peek() not in _DIGIT:
            raise self.fail("expected digit")
        start = self.i
        is_decimal = False
        while not self.eof():
            c = self.peek()
            if c in _DIGIT:
                self.i += 1
            elif c == "." and not is_decimal:
                if self.i - start > 12:
                    raise self.fail("decimal integer part too long")
                is_decimal = True
                self.i += 1
            else:
                break
            if not is_decimal and self.i - start > 15:
                raise self.fail("integer too long")
            if is_decimal and self.i - start > 16:
                raise self.fail("decimal too long")
        text = self.s[start : self.i]
        if not is_decimal:
            return sign * int(text)
        if text.endswith("."):
            raise self.fail("decimal ends with '.'")
        if len(text.split(".")[1]) > 3:
            raise self.fail("too many fractional digits")
        return sign * Decimal(text)

    def string(self) -> str:
        self.i += 1  # opening DQUOTE
        out = []
        while not self.eof():
            c = self.take()
            if c == "\\":
                if self.eof():
                    raise self.fail("dangling escape")
                n = self.take()
                if n not in ('"', "\\"):
                    raise self.fail("invalid escape")
                out.append(n)
            elif c == '"':
                return "".join(out)
            elif ord(c) < 0x20 or ord(c) > 0x7E:
                raise self.fail("invalid string character")
            else:
                out.append(c)
        raise self.fail("unterminated string")

    def token(self) -> Token:
        start = self.i
        self.i += 1
        while not self.eof() and self.peek() in _TOKEN_CHARS:
            self.i += 1
        return Token(self.s[start : self.i])

    def byte_sequence(self) -> bytes:
        self.i += 1
        end = self.s.find(":", self.i)
        if end < 0:
            raise self.fail("unterminated byte sequence")
        b64 = self.s[self.i : end]
        if any(ch not in _B64_CHARS for ch in b64):
            raise self.fail("invalid base64 character")
        self.i = end + 1
        try:
            return base64.b64decode(b64 + "=" * (-len(b64) % 4))
        except ValueError as exc:  # pragma: no cover - binascii.Error
            raise self.fail("invalid base64") from exc

    def boolean(self) -> bool:
        self.i += 1
        c = self.take()
        if c == "1":
            return True
        if c == "0":
            return False
        raise self.fail("invalid boolean")

    def display_string(self) -> DisplayString:
        self.i += 1
        if self.take() != '"':
            raise self.fail("expected '\"' after '%'")
        buf = bytearray()
        while not self.eof():
            c = self.take()
            if ord(c) < 0x20 or ord(c) > 0x7E:
                raise self.fail("invalid display string character")
            if c == "%":
                hexpart = self.s[self.i : self.i + 2]
                if len(hexpart) != 2 or any(h not in "0123456789abcdef" for h in hexpart):
                    raise self.fail("invalid percent escape")
                buf.append(int(hexpart, 16))
                self.i += 2
            elif c == '"':
                try:
                    return DisplayString(buf.decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise self.fail("invalid UTF-8 in display string") from exc
            else:
                buf.append(ord(c))
        raise self.fail("unterminated display string")


def parse_dictionary(data: str | bytes) -> dict[str, Member]:
    """Parse an RFC 9651 Dictionary.

    ``data`` may be ``bytes`` or ``str``; non-ASCII input fails, as the
    format operates on ASCII bytes only.
    """
    if isinstance(data, bytes):
        try:
            text = data.decode("ascii")
        except UnicodeDecodeError as exc:
            raise SFVParseError("non-ASCII input") from exc
    else:
        text = data
        if not text.isascii():
            raise SFVParseError("non-ASCII input")
    p = _Parser(text)
    p.skip_sp()
    result = p.dictionary()
    p.skip_sp()
    if not p.eof():  # pragma: no cover - dictionary() consumes everything
        raise p.fail("trailing characters")
    return result
