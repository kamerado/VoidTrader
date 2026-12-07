"""Read a strategy file *without running it*: which Strategy classes it defines, their
parameters (name, type, default, help text) and any syntax error.

The editor calls this on every save to build the parameter form, so it must be safe and
fast: it only parses the code (``ast``), it never executes it.
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field
from typing import Any

TYPES = {"int": int, "float": float, "bool": bool, "str": str}


@dataclass(slots=True)
class ParamInfo:
    name: str
    type: str  # int | float | bool | str
    default: Any
    help: str | None = None


@dataclass(slots=True)
class Preset:
    name: str
    params: dict[str, Any]


@dataclass(slots=True)
class ClassInfo:
    name: str
    doc: str | None
    line: int
    params: list[ParamInfo] = field(default_factory=list)
    #: Suggested settings: ``presets = {"label": {"param": value, ...}, ...}`` in the class.
    presets: list[Preset] = field(default_factory=list)


@dataclass(slots=True)
class CodeError:
    message: str
    line: int | None
    column: int | None


@dataclass(slots=True)
class CodeInfo:
    classes: list[ClassInfo]
    error: CodeError | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _constant(node: ast.expr | None) -> tuple[bool, Any]:
    if isinstance(node, ast.Constant):
        return True, node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int | float)
        and not isinstance(node.operand.value, bool)
    ):
        return True, -node.operand.value
    return False, None


def _annotation(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name) and node.id in TYPES:
        return node.id
    if isinstance(node, ast.Constant) and node.value in TYPES:
        return str(node.value)
    return None


def _help(lines: list[str], lineno: int) -> str | None:
    """``#: text`` on the line(s) above, or a trailing ``# text`` comment."""
    line = lines[lineno - 1] if 0 < lineno <= len(lines) else ""
    if "#" in line:
        trailing = line.split("#", 1)[1].strip()
        if trailing:
            return trailing
    above: list[str] = []
    i = lineno - 2
    while i >= 0 and lines[i].strip().startswith("#:"):
        above.insert(0, lines[i].strip()[2:].strip())
        i -= 1
    return " ".join(above) or None


def _params(cls: ast.ClassDef, lines: list[str]) -> list[ParamInfo]:
    out = []
    for stmt in cls.body:
        if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
            continue
        name = stmt.target.id
        typ = _annotation(stmt.annotation)
        ok, value = _constant(stmt.value)
        if name.startswith("_") or typ is None or not ok:
            continue
        if typ == "float" and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, TYPES[typ]) or (typ != "bool" and isinstance(value, bool)):
            continue
        out.append(ParamInfo(name, typ, value, _help(lines, stmt.lineno)))
    return out


def _presets(cls: ast.ClassDef, params: dict[str, ParamInfo]) -> list[Preset] | None:
    """``presets = {...}`` in the class body: a literal dict of label -> parameters. Values
    of unknown parameters or the wrong type are dropped (the editor fills a form with them).
    None when the class defines no presets."""
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value  # presets: ClassVar[...] = {...}
        else:
            continue
        if not (isinstance(target, ast.Name) and target.id == "presets"):
            continue
        try:
            raw = ast.literal_eval(value)
        except (ValueError, SyntaxError, TypeError):
            return []
        if not isinstance(raw, dict):
            return []
        out = []
        for label, values in raw.items():
            if not isinstance(label, str) or not isinstance(values, dict):
                continue
            clean: dict[str, Any] = {}
            for name, raw_value in values.items():
                p = params.get(name)
                if p is None:
                    continue
                v: Any = raw_value
                if p.type == "float" and isinstance(v, int) and not isinstance(v, bool):
                    v = float(v)
                if isinstance(v, TYPES[p.type]) and (p.type == "bool" or not isinstance(v, bool)):
                    clean[name] = v
            out.append(Preset(label, clean))
        return out
    return None


def inspect_code(code: str) -> CodeInfo:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return CodeInfo([], CodeError(exc.msg, exc.lineno, exc.offset))
    lines = code.splitlines()
    classes: dict[str, ClassInfo] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [
            b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else ""
            for b in node.bases
        ]
        parents = [classes[b] for b in bases if b in classes]
        if "Strategy" not in bases and not parents:
            continue
        params: dict[str, ParamInfo] = {}
        for parent in parents:  # inherited parameters first, like Strategy.parameters()
            params.update({p.name: p for p in parent.params})
        params.update({p.name: p for p in _params(node, lines)})
        presets = _presets(node, params)
        if presets is None:  # inherited, like the parameters
            presets = [p for parent in parents for p in parent.presets]
        classes[node.name] = ClassInfo(
            node.name, ast.get_docstring(node), node.lineno, list(params.values()), presets
        )
    error = None
    if not classes:
        error = CodeError("no Strategy subclass found (class MyBot(Strategy): ...)", None, None)
    return CodeInfo(list(classes.values()), error)
