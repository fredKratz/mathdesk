"""Make the Lean reader's prefix notation readable: `LE.le n 2` becomes `n ≤ 2`."""

from __future__ import annotations

import re

_INFIX = {
    "LE.le": "≤", "LT.lt": "<", "GE.ge": "≥", "GT.gt": ">", "Eq": "=", "Ne": "≠", "And": "∧", "Or": "∨", "Iff": "↔",
    "HAdd.hAdd": "+", "HSub.hSub": "-", "HMul.hMul": "*", "HDiv.hDiv": "/", "HPow.hPow": "^",
}  # fmt: skip
_TOKEN = re.compile(r"[()]|,|[^\s(),]+")


def _group(tokens: list[str], i: int) -> tuple[list, int]:
    out: list = []
    while i < len(tokens):
        if tokens[i] == "(":
            inner, i = _group(tokens, i + 1)
            out.append(inner)
        elif tokens[i] == ")":
            return out, i + 1
        else:
            out.append(tokens[i])
            i += 1
    return out, i


def _render(items: list) -> str:
    out: list[str] = []
    exists = False
    i = 0
    while i < len(items):
        x = items[i]
        args = items[i + 1 : i + 3]
        plain = len(args) == 2 and not any(a in (",", "→", ":", "=>") for a in args if isinstance(a, str))
        if isinstance(x, str) and plain and (x in _INFIX or x == "Membership.mem"):
            a, b = (_atom(y) for y in args)
            out.append(f"{b} ∈ {a}" if x == "Membership.mem" else f"{a} {_INFIX[x]} {b}")
            i += 3
        elif x == "Exists" and args and isinstance(args[0], str) and args[0] == "fun":
            out.append("∃")
            exists = True
            i += 2
        elif x == ",":
            if out:
                out[-1] += ","
            i += 1
        else:
            out.append(_atom(x) if isinstance(x, list) else ("," if x == "=>" and exists else x))
            exists = exists and x != "=>"
            i += 1
    return " ".join(out).replace(" ,", ",")


def _atom(x: str | list) -> str:
    if isinstance(x, str):
        return x
    text = _render(x)
    return text if " " not in text else f"({text})"


def readable(text: str, limit: int = 0) -> str:
    """Readable form of a statement. Falls back to the input if its brackets do not match."""
    if text.count("(") != text.count(")"):
        out = text
    else:
        out = _render(_group(_TOKEN.findall(text), 0)[0])
    return out if not limit or len(out) <= limit else out[: limit - 1] + "…"
