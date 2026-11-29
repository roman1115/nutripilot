"""Deterministic incremental JSON string-field extractor for streaming responses."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class _Frame:
    kind: str  # "object" | "array"
    # Object states: "key_or_end", "colon", "value", "comma_or_end"
    # Array states: "value_or_end", "comma_or_end"
    state: str
    current_key: str | None = None


@dataclass
class JsonStringFieldExtractor:
    """Extract and decode a target JSON string field incrementally without leaking raw JSON."""

    target_path: tuple[str, ...] = ("response", "message")
    _stack: list[_Frame] = field(default_factory=list, init=False)
    _string_mode: str | None = field(default=None, init=False)  # "key" | "value"
    _capture_value: bool = field(default=False, init=False)
    _key_chars: list[str] = field(default_factory=list, init=False)
    _in_primitive: bool = field(default=False, init=False)
    _escaped: bool = field(default=False, init=False)
    _unicode_buf: str | None = field(default=None, init=False)
    _high_surrogate: int | None = field(default=None, init=False)
    _completed_target: bool = field(default=False, init=False)
    _started: bool = field(default=False, init=False)
    _failed: bool = field(default=False, init=False)
    _emitted: bool = field(default=False, init=False)

    @property
    def emitted(self) -> bool:
        return self._emitted

    @property
    def failed(self) -> bool:
        return self._failed

    def feed(self, chunk: str) -> str:
        """Consume a raw JSON text chunk and return newly decoded target field text."""
        if self._failed or not chunk:
            return ""
        out: list[str] = []
        for ch in chunk:
            if self._failed:
                break
            if self._string_mode is not None:
                self._consume_string_char(ch, out)
                continue
            if self._in_primitive:
                if ch in " \t\r\n,}]":
                    self._in_primitive = False
                    self._finish_value()
                else:
                    continue
            if ch in " \t\r\n":
                continue
            if not self._stack:
                if self._started or ch != "{":
                    self._failed = True
                    break
                self._started = True
                self._stack.append(_Frame(kind="object", state="key_or_end"))
                continue

            top = self._stack[-1]
            if top.kind == "object":
                if top.state == "key_or_end":
                    if ch == "}":
                        self._pop_frame()
                    elif ch == '"':
                        self._string_mode = "key"
                        self._key_chars.clear()
                        self._escaped = False
                        self._unicode_buf = None
                        self._high_surrogate = None
                    else:
                        self._failed = True
                        break
                elif top.state == "colon":
                    if ch == ":":
                        top.state = "value"
                    else:
                        self._failed = True
                        break
                elif top.state == "value":
                    self._start_value(ch)
                elif top.state == "comma_or_end":
                    if ch == ",":
                        top.state = "key_or_end"
                        top.current_key = None
                    elif ch == "}":
                        self._pop_frame()
                    else:
                        self._failed = True
                        break
            else:  # array
                if top.state == "value_or_end":
                    if ch == "]":
                        self._pop_frame()
                    else:
                        self._start_value(ch)
                elif top.state == "comma_or_end":
                    if ch == ",":
                        top.state = "value_or_end"
                    elif ch == "]":
                        self._pop_frame()
                    else:
                        self._failed = True
                        break

        result = "".join(out)
        if result:
            self._emitted = True
        return result

    def _matches_target(self) -> bool:
        if self._completed_target or len(self._stack) != len(self.target_path):
            return False
        return all(
            frame.kind == "object" and frame.current_key == expected
            for frame, expected in zip(self._stack, self.target_path, strict=True)
        )

    def _start_value(self, ch: str) -> None:
        if ch == "{":
            self._stack.append(_Frame(kind="object", state="key_or_end"))
        elif ch == "[":
            self._stack.append(_Frame(kind="array", state="value_or_end"))
        elif ch == '"':
            self._string_mode = "value"
            self._capture_value = self._matches_target()
            self._escaped = False
            self._unicode_buf = None
            self._high_surrogate = None
        elif ch in "-0123456789tfn":
            self._in_primitive = True
        else:
            self._failed = True

    def _finish_value(self) -> None:
        if self._stack:
            self._stack[-1].state = "comma_or_end"

    def _pop_frame(self) -> None:
        self._stack.pop()
        self._finish_value()

    def _consume_string_char(self, ch: str, out: list[str]) -> None:
        capture = self._string_mode == "key" or self._capture_value
        if self._unicode_buf is not None:
            if ch not in "0123456789abcdefABCDEF":
                self._failed = True
                return
            self._unicode_buf += ch
            if len(self._unicode_buf) < 4:
                return
            code = int(self._unicode_buf, 16)
            self._unicode_buf = None
            if 0xD800 <= code <= 0xDBFF:
                if self._high_surrogate is not None and capture:
                    self._append_decoded("\ufffd", out)
                self._high_surrogate = code
                return
            if 0xDC00 <= code <= 0xDFFF and self._high_surrogate is not None:
                combined = (
                    0x10000 + ((self._high_surrogate - 0xD800) << 10) + (code - 0xDC00)
                )
                self._high_surrogate = None
                if capture:
                    self._append_decoded(chr(combined), out)
                return
            if self._high_surrogate is not None:
                self._high_surrogate = None
                if capture:
                    self._append_decoded("\ufffd", out)
            if capture:
                self._append_decoded("\ufffd" if 0xDC00 <= code <= 0xDFFF else chr(code), out)
            return

        if self._high_surrogate is not None and not (self._escaped and ch == "u"):
            # Previous high surrogate was not followed by a valid \uXXXX escape.
            pass

        if self._escaped:
            self._escaped = False
            if ch == "u":
                self._unicode_buf = ""
                return
            if self._high_surrogate is not None:
                self._high_surrogate = None
                if capture:
                    self._append_decoded("\ufffd", out)
            simple = {
                '"': '"',
                "\\": "\\",
                "/": "/",
                "b": "\b",
                "f": "\f",
                "n": "\n",
                "r": "\r",
                "t": "\t",
            }.get(ch)
            if simple is None:
                self._failed = True
                return
            if capture:
                self._append_decoded(simple, out)
            return

        if ch == "\\":
            self._escaped = True
            return

        if self._high_surrogate is not None:
            self._high_surrogate = None
            if capture:
                self._append_decoded("\ufffd", out)

        if ch == '"':
            mode = self._string_mode
            self._string_mode = None
            if mode == "key":
                self._stack[-1].current_key = "".join(self._key_chars)
                self._stack[-1].state = "colon"
                self._key_chars.clear()
            else:
                if self._capture_value:
                    self._completed_target = True
                self._capture_value = False
                self._finish_value()
            return

        if capture:
            self._append_decoded(ch, out)

    def _append_decoded(self, text: str, out: list[str]) -> None:
        if self._string_mode == "key":
            self._key_chars.append(text)
        elif self._capture_value:
            out.append(text)
