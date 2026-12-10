"""Incremental reader for the LLM's JSON reply, so Riya can start talking before the reply is complete.

The model streams one JSON object whose keys come in spoken order (see prompts.RESPONSE_SCHEMA).
We only care about *top-level* fields and report three kinds of events while tokens arrive:

  ("key", name, None)        a top-level key was read (so every earlier key is finished or absent)
  ("partial", name, text)    a top-level string value is still streaming; text = decoded so far
  ("field", name, value)     a top-level value is complete (nested objects arrive whole)
  ("nested", name, raw)      a top-level object/array is still streaming; raw = its text so far

It never raises on malformed input: the full text is parsed again at the end by the caller, so this
is only ever an early, best-effort view.
"""
import json
import re

_WS = " \t\r\n"


def decode_partial(raw: str) -> str:
    """Decode the inside of a JSON string that may be cut mid-escape."""
    for cut in range(0, 7):
        piece = raw[: len(raw) - cut] if cut else raw
        try:
            return json.loads(f'"{piece}"')
        except ValueError:
            continue
    return re.sub(r"\\.?", "", raw)


class FieldStream:
    def __init__(self) -> None:
        self.text = ""
        self._i = 0
        self._depth = 0
        self._in_str = False
        self._esc = False
        self._str_start = 0
        self._expect = "open"  # open | key | colon | value | literal | nested | comma | done
        self._key: str | None = None
        self._val_start = 0
        self._partial_sent = ""
        self.fields: dict = {}
        self.keys: list[str] = []

    @property
    def in_string_value(self) -> bool:
        return self._expect == "value_str"

    def feed(self, chunk: str) -> list[tuple[str, str, object]]:
        self.text += chunk
        out: list[tuple[str, str, object]] = []
        t = self.text
        while self._i < len(t):
            c = t[self._i]
            e = self._expect
            if e == "done":
                break
            if self._in_str:
                if self._esc:
                    self._esc = False
                elif c == "\\":
                    self._esc = True
                elif c == '"':
                    self._in_str = False
                    if e == "key_str":
                        self._key = _loads(t[self._str_start : self._i + 1])
                        if isinstance(self._key, str):
                            self.keys.append(self._key)
                            out.append(("key", self._key, None))
                        self._expect = "colon"
                    elif e == "value_str":
                        self._finish(_loads(t[self._val_start : self._i + 1]), out)
                    # strings inside nested values just end; depth tracking continues
                self._i += 1
                continue

            if e == "open":
                if c == "{":
                    self._depth = 1
                    self._expect = "key"
            elif e == "key":
                if c == '"':
                    self._in_str, self._str_start, self._expect = True, self._i, "key_str"
                elif c == "}":
                    self._expect = "done"
            elif e == "colon":
                if c == ":":
                    self._expect = "value"
            elif e == "value":
                if c in _WS:
                    pass
                elif c == '"':
                    self._in_str, self._val_start, self._expect = True, self._i, "value_str"
                    self._partial_sent = ""
                elif c in "{[":
                    self._val_start, self._expect, self._depth = self._i, "nested", 2
                else:
                    self._val_start, self._expect = self._i, "literal"
            elif e == "literal":
                if c in ",}":
                    self._finish(_loads(t[self._val_start : self._i].strip()), out)
                    if c == "}":
                        self._expect = "done"
                    else:
                        self._expect = "key"
            elif e == "nested":
                if c == '"':
                    self._in_str = True
                elif c in "{[":
                    self._depth += 1
                elif c in "}]":
                    self._depth -= 1
                    if self._depth == 1:
                        self._finish(_loads(t[self._val_start : self._i + 1]), out)
            elif e == "comma":
                if c == ",":
                    self._expect = "key"
                elif c == "}":
                    self._expect = "done"
            self._i += 1

        if self._expect == "nested" and self._key:
            out.append(("nested", self._key, t[self._val_start : self._i]))
        if self._expect == "value_str" and self._key:
            so_far = decode_partial(t[self._val_start + 1 : self._i - (1 if self._esc else 0)])
            if so_far != self._partial_sent:
                self._partial_sent = so_far
                out.append(("partial", self._key, so_far))
        return out

    def _finish(self, value, out: list) -> None:
        if self._key is not None:
            self.fields[self._key] = value
            out.append(("field", self._key, value))
        self._key = None
        self._expect = "comma"


def _loads(s: str):
    try:
        return json.loads(s)
    except ValueError:
        return None
