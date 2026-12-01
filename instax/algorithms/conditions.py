"""A small, safe condition language shared by algorithms and workflows.

Conditions are plain data (so they can live in YAML/JSON)::

    {"field": "text", "op": "icontains", "value": "price"}
    {"all": [cond, cond]}  {"any": [cond, cond]}  {"not": cond}

Fields are dotted paths into the event payload (dict keys or attributes).
Nothing is ever ``eval``-ed.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from instax.exceptions import WorkflowError
from instax.utils import extract_hashtags

_MISSING = object()


def get_field(data: Any, path: str) -> Any:
    """Resolve ``a.b.0.c`` against dicts, lists and attributes."""
    if path in ("", "."):
        return data
    cur = data
    for part in path.split("."):
        if cur is None:
            return _MISSING
        if isinstance(cur, dict):
            cur = cur.get(part, _MISSING)
        elif isinstance(cur, (list, tuple)) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else _MISSING
        else:
            cur = getattr(cur, part, _MISSING)
        if cur is _MISSING:
            return _MISSING
    return cur


def _num(v: Any) -> float:
    return float(v)


def _contains(a: Any, b: Any) -> bool:
    if isinstance(a, str):
        return str(b) in a
    try:
        return b in a
    except TypeError:
        return False


OPS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "gt": lambda a, b: _num(a) > _num(b),
    "gte": lambda a, b: _num(a) >= _num(b),
    "lt": lambda a, b: _num(a) < _num(b),
    "lte": lambda a, b: _num(a) <= _num(b),
    "contains": _contains,
    "not_contains": lambda a, b: not _contains(a, b),
    "icontains": lambda a, b: str(b).lower() in str(a).lower(),
    "contains_any": lambda a, b: any(str(x).lower() in str(a).lower() for x in b),
    "contains_all": lambda a, b: all(str(x).lower() in str(a).lower() for x in b),
    "startswith": lambda a, b: str(a).startswith(str(b)),
    "endswith": lambda a, b: str(a).endswith(str(b)),
    "regex": lambda a, b: re.search(str(b), str(a), re.IGNORECASE) is not None,
    "in": lambda a, b: a in b,
    "not_in": lambda a, b: a not in b,
    "has_hashtag": lambda a, b: str(b).lower().lstrip("#") in extract_hashtags(str(a)),
    "len_gt": lambda a, b: len(a) > int(b),
    "len_lt": lambda a, b: len(a) < int(b),
    "is_true": lambda a, b: bool(a),
    "is_false": lambda a, b: not bool(a),
}
UNARY = {"exists", "missing", "empty", "not_empty", "is_true", "is_false"}


def validate_condition(cond: Any, path: str = "condition") -> None:
    if cond is None or cond is True:
        return
    if not isinstance(cond, dict):
        raise WorkflowError(f"{path}: a condition must be a mapping")
    if "all" in cond or "any" in cond:
        key = "all" if "all" in cond else "any"
        if not isinstance(cond[key], list):
            raise WorkflowError(f"{path}.{key} must be a list")
        for i, c in enumerate(cond[key]):
            validate_condition(c, f"{path}.{key}[{i}]")
        return
    if "not" in cond:
        validate_condition(cond["not"], f"{path}.not")
        return
    if "field" not in cond or "op" not in cond:
        raise WorkflowError(f"{path}: needs 'field' and 'op' (or all/any/not)")
    op = cond["op"]
    if op not in OPS and op not in UNARY:
        raise WorkflowError(f"{path}: unknown op {op!r}; valid: {sorted(set(OPS) | UNARY)}")
    if op not in UNARY and "value" not in cond:
        raise WorkflowError(f"{path}: op {op!r} needs a 'value'")
    if op == "regex":
        try:
            re.compile(str(cond["value"]))
        except re.error as exc:
            raise WorkflowError(f"{path}: invalid regex: {exc}") from exc


def evaluate(cond: Any, data: Any) -> bool:
    """Evaluate a condition against ``data``. Type errors count as 'no match'."""
    if cond is None or cond is True:
        return True
    if "all" in cond:
        return all(evaluate(c, data) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, data) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], data)
    value = get_field(data, cond["field"])
    op = cond["op"]
    if op == "exists":
        return value is not _MISSING and value is not None
    if op == "missing":
        return value is _MISSING or value is None
    if op == "empty":
        return value is _MISSING or not value
    if op == "not_empty":
        return value is not _MISSING and bool(value)
    if value is _MISSING:
        return False
    try:
        return bool(OPS[op](value, cond.get("value")))
    except (TypeError, ValueError):
        return False


__all__ = ["OPS", "evaluate", "get_field", "validate_condition"]
