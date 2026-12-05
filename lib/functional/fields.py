"""fields.py — the small validators of the `3d.functional/1` contract (stdlib only).

WHAT: `bad`, `mapping`, `number`, `text`, `name`, `flag` turn a YAML value into a typed one or raise
  `errors.InvalidArgument` that names the YAML path (`mates[0].loads[1].force_n`) and the accepted values (exit 2).
WHY: `assembly.spec` has the same helpers but labels every error `assembly:`; a contract error must say `lint:`.
  The vector parsers are shared (`assembly.vec`), only the error header differs.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from assembly.spec import IDENT
from errors import InvalidArgument

CMD = "lint"


def bad(where: str, got: Any, accepted: Sequence[str], extra: str | None = None) -> InvalidArgument:
    return InvalidArgument(
        where, got if isinstance(got, str) else repr(got), list(accepted), command=CMD, extra=extra
    )


def mapping(value: Any, where: str, allowed: Sequence[str] | None = None) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise bad(where, value, ["a mapping"])
    if allowed is not None:
        unknown = [k for k in value if k not in allowed]
        if unknown:
            raise bad(f"{where}.{unknown[0]}", "unknown key", list(allowed))
    return value


def number(
    value: Any,
    where: str,
    *,
    positive: bool = False,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise bad(where, value, ["a finite number"])
    out = float(value)
    if positive and out <= 0:
        raise bad(where, value, ["a number > 0"])
    if minimum is not None and out < minimum:
        raise bad(where, value, [f"a number >= {minimum:g}"])
    if maximum is not None and out > maximum:
        raise bad(where, value, [f"a number <= {maximum:g}"])
    return out


def opt_number(raw: Mapping[str, Any], key: str, where: str, **kw: Any) -> float | None:
    return None if raw.get(key) is None else number(raw[key], f"{where}.{key}", **kw)


def text(value: Any, where: str, accepted: str = "a non-empty text") -> str:
    if not isinstance(value, str) or not value.strip():
        raise bad(where, value, [accepted])
    return value.strip()


def name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not IDENT.match(value):
        raise bad(where, value, ["a name of letters, digits, `_`, `-`, `.` (no spaces)"])
    return value


def flag(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise bad(where, value, ["true", "false"])
    return value
