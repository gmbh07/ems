"""Kleiner, sicherer Ausdrucks-Auswerter für Geräteprofile (kein eval()).

Erlaubt: Arithmetik, Vergleiche, Bit-Operationen, `a if b else c`, and/or/not
sowie die Funktionen min, max, abs, round, int, float, clamp, nz.
Ist eine verwendete Variable None (Wert nicht verfügbar), ist das Ergebnis None,
außer sie wird mit nz(x, default=0) abgefangen.
"""
from __future__ import annotations

import ast
import operator
from functools import lru_cache


def _num(*xs) -> None:
    if any(not isinstance(x, (int, float)) for x in xs):
        raise TypeError("keine Zahl")


def _pow(a, b):
    """Potenz mit Kommazahlen: ganzzahlig würde 9**9**9 das EMS anhalten."""
    _num(a, b)
    r = float(a) ** float(b)
    if isinstance(r, complex):
        raise TypeError("keine reelle Zahl")
    return int(r) if isinstance(a, int) and isinstance(b, int) and b >= 0 and abs(r) < 2 ** 53 else r


def _mul(a, b):
    _num(a, b)                                    # Text mal Zahl ergäbe beliebig lange Texte
    return a * b


def _shl(a, b):
    if not 0 <= b <= 64:
        raise TypeError("Verschiebung nicht erlaubt")
    return a << b


_BIN = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: _mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: _pow, ast.BitAnd: operator.and_, ast.BitOr: operator.or_,
    ast.BitXor: operator.xor, ast.LShift: _shl, ast.RShift: operator.rshift,
}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Not: operator.not_, ast.Invert: operator.invert}
_CMP = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
}


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def _nz(x, default=0):
    return default if x is None else x


def _iec(state, default=0):
    """IEC-61851-Ladezustand (Buchstabe, String oder ASCII-Code) -> 0 getrennt, 1 verbunden, 2 lädt, 3 Fehler."""
    if state is None:
        return default
    if isinstance(state, (int, float)):
        state = chr(int(state) & 0xFF) if 65 <= int(state) & 0xFF <= 70 else ""
    s = str(state).strip().upper()[:1]
    return {"A": 0, "B": 1, "C": 2, "D": 2, "E": 3, "F": 3}.get(s, default)


def _contains(s, sub):
    return s is not None and str(sub).lower() in str(s).lower()


def _bit(x, n):
    return None if x is None else (int(x) >> int(n)) & 1


_FUNCS = {
    "min": min, "max": max, "abs": abs, "round": round,
    "int": int, "float": float, "clamp": _clamp, "nz": _nz, "iec": _iec, "bit": _bit, "contains": _contains,
}


class ExprError(Exception):
    pass


@lru_cache(maxsize=1024)
def _compile(src: str) -> ast.AST:
    tree = ast.parse(src, mode="eval")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
                             ast.IfExp, ast.Name, ast.Constant, ast.Load, ast.Call,
                             ast.And, ast.Or, *_BIN, *_UNARY, *_CMP)):
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS or node.keywords:
                    raise ExprError(f"Funktion nicht erlaubt in: {src}")
            continue
        raise ExprError(f"Nicht erlaubter Ausdruck ({type(node).__name__}) in: {src}")
    return tree.body


def _eval(node, env):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in ("True", "False", "None"):
            return {"True": True, "False": False, "None": None}[node.id]
        raise ExprError(f"Unbekannter Name: {node.id}")
    if isinstance(node, ast.BinOp):
        return _BIN[type(node.op)](_eval(node.left, env), _eval(node.right, env))
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval(node.operand, env))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result = True
            for v in node.values:
                result = _eval(v, env)
                if not result:
                    return result
            return result
        result = False
        for v in node.values:
            result = _eval(v, env)
            if result:
                return result
        return result
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval(comp, env)
            if not _CMP[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval(node.body, env) if _eval(node.test, env) else _eval(node.orelse, env)
    if isinstance(node, ast.Call):
        return _FUNCS[node.func.id](*[_eval(a, env) for a in node.args])
    raise ExprError(f"Nicht unterstützt: {type(node).__name__}")


def validate(src: str) -> None:
    _compile(str(src))


def evaluate(src, env: dict):
    """Wertet einen Ausdruck aus. Zahlen werden direkt zurückgegeben. Fehlende Werte ergeben None."""
    if isinstance(src, (int, float)):
        return src
    node = _compile(str(src))
    try:
        return _eval(node, env)
    except TypeError:
        # typischerweise Rechnen mit None -> Wert nicht verfügbar
        return None
    except (ZeroDivisionError, OverflowError):
        return None
