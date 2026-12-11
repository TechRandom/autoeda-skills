"""The simulation case: one small circuit cut from a design, with everything needed to judge it.

A case is plain JSON, so the generators in `blocks.py`, a hand-written entry in `design["sim"]["cases"]`
and a test all use the same form (docs/simulation.md has the full description):

    {
      "id": "led.D1", "block": "led_branch", "title": "...",
      "subgraph": {"parts": ["R3", "D1"], "nets": ["+3V3", "LED_A", "GND"]},
      "inputs":  {"v_src": {"nom": 3.3, "min": 3.234, "max": 3.366, "unit": "V", "source": "..."}},
      "outputs": {"i_led": {"expr": "(v_src - vf) / r", "unit": "A", "what": "LED current"}},
      "requirements": [{"id": "led.D1.max", "output": "i_led", "max": 0.025, "text": "...", "source": "..."}],
      "assumptions": ["..."],
      "models": [{"name": "DLED", "kind": "fitted", "source": "...", "pin_order": "...", "valid": {"i_led": [1e-4, 0.025]}}],
      "spice": {"circuit": "...{v_src}...", "analysis": ["op"], "measures": [{"name": "i_led", "line": "i(vsink)"}]},
      "sweep": {"input": "i_load", "from": 0, "to": 0.2, "points": 41, "outputs": ["vout"]},
      "unverified": "why the case cannot be judged (optional)"
    }

Inputs are ranges; the corners are every combination of their ends. Outputs are expressions over the
inputs and earlier outputs, evaluated by a small safe evaluator (numbers, + - * / **, min, max, exp,
log, sqrt, abs): no Python is run from a design file.
"""

from __future__ import annotations

import ast
import itertools
import math
from typing import Any

MAX_FULL_CORNERS = 10  # inputs with a range; above this, one-at-a-time extremes only

_FUNCS = {"min": min, "max": max, "exp": math.exp, "log": math.log, "ln": math.log, "sqrt": math.sqrt,
          "abs": abs}
_BIN = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b, ast.Pow: lambda a, b: a ** b}


class CaseError(ValueError):
    pass


def evaluate(expr: str, env: dict[str, float]) -> float:
    """Evaluate an arithmetic expression over `env` without exec/eval."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise CaseError(f"bad expression {expr!r}: {e}") from e

    def ev(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise CaseError(f"unknown name {node.id!r} in {expr!r}")
            return float(env[node.id])
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
            return _BIN[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS \
                and not node.keywords:
            return float(_FUNCS[node.func.id](*[ev(a) for a in node.args]))
        raise CaseError(f"not allowed in an expression: {ast.dump(node)[:60]} ({expr!r})")

    return ev(tree)


def validate(case: dict) -> list[str]:
    """Problems with a case's shape (empty when it is usable)."""
    errs = []
    for key in ("id", "block", "inputs", "outputs"):
        if key not in case:
            errs.append(f"missing {key}")
    if errs:
        return errs
    for name, spec in case["inputs"].items():
        if not isinstance(spec, dict) or "nom" not in spec:
            errs.append(f"input {name}: needs nom (and min/max for a range)")
            continue
        lo, hi = spec.get("min", spec["nom"]), spec.get("max", spec["nom"])
        if lo > hi:
            errs.append(f"input {name}: min {lo} > max {hi}")
        if not spec.get("source"):
            errs.append(f"input {name}: no source")
    known = set(case["inputs"])
    for name, spec in case["outputs"].items():
        if "expr" not in spec:
            errs.append(f"output {name}: no expr")
        known.add(name)
    for req in case.get("requirements", []):
        if req.get("output") not in known:
            errs.append(f"requirement {req.get('id')}: unknown output {req.get('output')!r}")
        if "min" not in req and "max" not in req:
            errs.append(f"requirement {req.get('id')}: needs min or max")
    return errs


def ranged(case: dict) -> list[str]:
    return [n for n, s in case["inputs"].items() if s.get("min", s["nom"]) != s.get("max", s["nom"])]


def corners(case: dict) -> list[dict[str, Any]]:
    """[{"label", "values"}]: nominal first, then every combination of range ends (or, with too many
    ranged inputs, each input at each end alone)."""
    nom = {n: s["nom"] for n, s in case["inputs"].items()}
    out = [{"label": "nominal", "values": dict(nom)}]
    names = ranged(case)
    if len(names) <= MAX_FULL_CORNERS:
        for ends in itertools.product(("min", "max"), repeat=len(names)):
            vals = dict(nom)
            for n, e in zip(names, ends):
                vals[n] = case["inputs"][n].get(e, nom[n])
            out.append({"label": ",".join(f"{n}={e}" for n, e in zip(names, ends)), "values": vals})
    else:
        for n in names:
            for e in ("min", "max"):
                vals = dict(nom)
                vals[n] = case["inputs"][n][e]
                out.append({"label": f"{n}={e}", "values": vals})
    return out


def names_in(expr: str) -> set[str]:
    return {n.id for n in ast.walk(ast.parse(expr, mode="eval")) if isinstance(n, ast.Name)} - set(_FUNCS)


def dependents(case: dict, roots: set[str]) -> set[str]:
    """`roots` and every output computed (directly or not) from one of them."""
    out = set(roots)
    for name, spec in case["outputs"].items():
        if names_in(spec["expr"]) & out:
            out.add(name)
    return out


def outputs_at(case: dict, values: dict[str, float], overrides: dict[str, float] | None = None
               ) -> dict[str, float | None]:
    """Every output at one set of input values (None where the expression fails, e.g. log of <= 0).
    `overrides` replaces named outputs (with SPICE results) before later outputs use them."""
    env = dict(values)
    res: dict[str, float | None] = {}
    for name, spec in case["outputs"].items():
        if overrides and name in overrides:
            res[name] = env[name] = overrides[name]
            continue
        try:
            v = evaluate(spec["expr"], env)
            if math.isnan(v) or math.isinf(v):
                v = None
        except (ZeroDivisionError, ValueError, OverflowError):
            v = None
        res[name] = v
        if v is not None:
            env[name] = v
    return res


def requirement_text(req: dict, unit: str) -> str:
    parts = []
    if "min" in req:
        parts.append(f">= {fmt(req['min'], unit)}")
    if "max" in req:
        parts.append(f"<= {fmt(req['max'], unit)}")
    return " and ".join(parts)


def fmt(v: float | None, unit: str = "") -> str:
    if v is None:
        return "n/a"
    if v == 0:
        return f"0 {unit}".strip()
    a = abs(v)
    for scale, prefix in ((1, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n")):
        if a >= scale * 0.9999 or scale == 1e-9:
            if unit in ("", "C", "%", "C/W", "x"):
                return f"{v:.4g} {unit}".strip()
            return f"{v / scale:.4g} {prefix}{unit}"
    return f"{v:.4g} {unit}"
