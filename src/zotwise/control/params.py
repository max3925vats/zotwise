"""Typed parameters of the control actions, and how each value becomes argv.

A caller (the app, a chat, `zotwise control start`) gives values by name; each is checked against its type and
turned into argv words that follow a fixed flag. Nothing a caller types is ever joined into a shell string, and a
text value may not start with "-", so it can never be read as an option of the command it is passed to.
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = ["KINDS", "Param", "ParamError", "build_args", "coerce"]


class ParamError(ValueError):
    """A parameter value is missing, unknown, of the wrong type or out of range; str() is the one line."""


# Each pattern is anchored at both ends; a value that does not match is refused, never trimmed to fit.
PATTERNS: Dict[str, re.Pattern[str]] = {
    "key": re.compile(r"^[A-Z0-9]{8}$"),                         # a Zotero item key
    "key_repeat": re.compile(r"^[A-Z0-9]{8}=[1-9][0-9]{0,2}$"),   # KEY=REPEAT for adopt
    # A pending merge entry's id: the consolidate run's stamp and the entry's place in that run.
    "merge_id": re.compile(r"^[0-9]{8}T[0-9]{6}Z-[1-9][0-9]{0,5}$"),
    "run_id": re.compile(r"^[0-9]{8}T[0-9]{6}Z$"),                # a consolidate run's UTC stamp
    "name": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),     # an experiment, eval or arm name
    "model": re.compile(r"^[a-z0-9][a-z0-9.-]{1,79}$"),           # a model id
    "model_effort": re.compile(r"^[a-z0-9][a-z0-9.-]{1,79}(:[a-z]+)?$"),
    "date": re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
    "month": re.compile(r"^[0-9]{4}-[0-9]{2}$"),
    "month_or_date": re.compile(r"^[0-9]{4}-[0-9]{2}(-[0-9]{2})?$"),
    "ids": re.compile(r"^[0-9]{1,4}(,[0-9]{1,4})*$"),             # question ids such as 1,2,19
    "uid": re.compile(r"^[0-9]{1,12}$"),                          # an IMAP message uid
}
# Free text (a collection, a concept name, a path): printable, no leading "-", bounded.
_TEXT = re.compile(r"^[^-\x00-\x1f\x7f][^\x00-\x1f\x7f]{0,299}$")
KINDS = ("int", "float", "bool", "enum", "text", "path", *PATTERNS)


@dataclass(frozen=True)
class Param:
    """One parameter. `flag` is the option it is passed with ("" for a positional value); `many` takes a list;
    `cap` names the `[control]` key that bounds it (and makes it required); `prefill` names a config.toml key
    whose value the app's form starts at (the person may change it)."""

    name: str
    kind: str
    help: str
    flag: str = ""
    default: Any = None
    required: bool = False
    many: bool = False
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    choices: Tuple[str, ...] = ()
    cap: str = ""
    prefill: str = ""

    def describe(self) -> Dict[str, Any]:
        """The parameter as the app and `control actions --json` show it."""
        out: Dict[str, Any] = {"name": self.name, "kind": self.kind, "help": self.help,
                               "required": self.required or bool(self.cap), "many": self.many,
                               "default": self.default, "prefill": self.prefill}
        for field in ("minimum", "maximum"):
            if getattr(self, field) is not None:
                out[field] = getattr(self, field)
        if self.choices:
            out["choices"] = list(self.choices)
        if self.cap:
            out["cap"] = self.cap
        return out


def _one(p: Param, value: Any) -> Any:
    """One value checked against the parameter's kind; the value as it goes on argv (a str, or a bool for a
    flag)."""
    if p.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false", "yes", "no", "1", "0"):
            return value.lower() in ("true", "yes", "1")
        raise ParamError(f"{p.name}: true or false, got {value!r}")
    if p.kind in ("int", "float"):
        number = _number(p, value)
        if p.minimum is not None and number < p.minimum:
            raise ParamError(f"{p.name}: at least {p.minimum:g}, got {number:g}")
        if p.maximum is not None and number > p.maximum:
            raise ParamError(f"{p.name}: at most {p.maximum:g}, got {number:g}")
        return str(int(number)) if p.kind == "int" else f"{number:g}"
    text = value if isinstance(value, str) else None
    if text is None:
        raise ParamError(f"{p.name}: text expected, got {value!r}")
    if p.kind == "enum":
        if text not in p.choices:
            raise ParamError(f"{p.name}: one of {', '.join(p.choices)}, got {text!r}")
        return text
    if p.kind in ("text", "path"):
        if not _TEXT.match(text):
            raise ParamError(f"{p.name}: plain text that does not start with '-', at most 300 characters")
        return text
    if not PATTERNS[p.kind].match(text):
        raise ParamError(f"{p.name}: {text!r} is not a valid {p.kind.replace('_', ' ')}")
    if p.kind in ("date",):
        try:
            date.fromisoformat(text)
        except ValueError:
            raise ParamError(f"{p.name}: {text!r} is not a calendar date") from None
    return text


def _number(p: Param, value: Any) -> float:
    if isinstance(value, bool):
        raise ParamError(f"{p.name}: a number, got {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ParamError(f"{p.name}: a number, got {value!r}") from None
    if p.kind == "int" and number != int(number):
        raise ParamError(f"{p.name}: a whole number, got {value!r}")
    return number


def coerce(p: Param, value: Any) -> Any:
    """The checked value: a list for a `many` parameter, else one. A string of keys or ids is split on spaces and
    commas; a string of free text (concept names, which hold both) only on new lines, one value per line."""
    if not p.many:
        return _one(p, value)
    items: Sequence[Any]
    if isinstance(value, str) and p.kind in ("text", "path"):
        items = [v.strip() for v in value.splitlines() if v.strip()]
    elif isinstance(value, str):
        items = [v for v in re.split(r"[\s,]+", value) if v]
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        items = [value]
    if not items:
        raise ParamError(f"{p.name}: at least one value")
    if len(items) > 500:
        raise ParamError(f"{p.name}: at most 500 values")
    return [_one(p, v) for v in items]


def build_args(params: Sequence[Param], given: Mapping[str, Any], caps: Mapping[str, int]) -> Tuple[List[str],
                                                                                                    Dict[str, Any]]:
    """(argv words, the checked values) for one start. Unknown names, a missing required value and a value over
    its `[control]` cap are refused, each naming what to change."""
    known = {p.name for p in params}
    unknown = sorted(set(given) - known)
    if unknown:
        raise ParamError(f"unknown parameter(s) {', '.join(unknown)}; this action takes "
                         f"{', '.join(sorted(known)) or 'none'}")
    # Positional values go first: an option taking several values would otherwise swallow them.
    positional: List[str] = []
    words: List[str] = []
    checked: Dict[str, Any] = {}
    for p in params:
        raw = given.get(p.name)
        if raw is None or raw == "" or raw == []:
            if p.required or p.cap:
                raise ParamError(f"{p.name} is required" + (f" (at most {caps.get(p.cap)}, [control] {p.cap})"
                                                              if p.cap else ""))
            if p.default is None or p.default is False:
                continue
            raw = p.default
        value = coerce(p, raw)
        if p.cap:
            cap = caps.get(p.cap)
            if cap is not None and float(value) > cap:
                raise ParamError(f"{p.name} {value} is over the cap of {cap}; change {p.cap} in the [control] "
                                 f"table of config.toml to allow more per start")
        checked[p.name] = value
        if p.flag:
            words += _words(p, value)
        else:
            positional += _words(p, value)
    return positional + words, checked


def _words(p: Param, value: Any) -> List[str]:
    if p.kind == "bool":
        return [p.flag] if value and p.flag else []
    values = value if isinstance(value, list) else [value]
    return [p.flag, *values] if p.flag else list(values)
