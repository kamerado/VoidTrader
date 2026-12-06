"""Load a strategy class from a Python file.

The file is executed like any Python module, so only load strategies you wrote or
trust — the same as running ``python yourfile.py``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import linecache
import sys
import traceback
import types
from pathlib import Path

from voidtrader.sdk.strategy import Strategy

#: File name shown in tracebacks of code loaded from the editor.
SOURCE_NAME = "<strategy>"


def _pick(found: dict[str, type[Strategy]], where: str, class_name: str | None) -> type[Strategy]:
    if class_name is not None:
        if class_name not in found:
            have = ", ".join(found) or "none"
            raise ValueError(f"{where} has no strategy class {class_name!r} (found: {have})")
        return found[class_name]
    if not found:
        raise ValueError(f"{where} defines no Strategy subclass")
    if len(found) > 1:
        raise ValueError(f"{where} defines several strategies ({', '.join(found)}); pick one")
    return next(iter(found.values()))


def _strategies(module: types.ModuleType) -> dict[str, type[Strategy]]:
    return {
        obj.__name__: obj
        for obj in vars(module).values()
        if inspect.isclass(obj)
        and issubclass(obj, Strategy)
        and obj is not Strategy
        and obj.__module__ == module.__name__
    }


def load_strategy_source(code: str, class_name: str | None = None) -> type[Strategy]:
    """Load a strategy from source text (the browser editor). Tracebacks point at its lines."""
    digest = hashlib.sha1(code.encode(), usedforsecurity=False).hexdigest()[:12]
    name = f"vt_strategy_src_{digest}"
    lines = code.splitlines(keepends=True)
    linecache.cache[SOURCE_NAME] = (len(code), None, lines, SOURCE_NAME)
    module = types.ModuleType(name)
    module.__file__ = SOURCE_NAME
    sys.modules[name] = module
    try:
        exec(compile(code, SOURCE_NAME, "exec"), module.__dict__)  # the user's own bot
    except Exception:
        sys.modules.pop(name, None)
        raise
    return _pick(_strategies(module), "the code", class_name)


def describe_error(exc: BaseException) -> tuple[str, int | None]:
    """A readable error for a failed run, and the strategy line it happened on (if any).
    Only the strategy's own frames are shown: platform internals are noise to the author."""
    line: int | None = None
    if isinstance(exc, SyntaxError) and exc.filename == SOURCE_NAME:
        line = exc.lineno
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == SOURCE_NAME]
    if frames:
        line = frames[-1].lineno
    parts = [f"{type(exc).__name__}: {exc}"]
    for f in frames[-5:]:
        parts.append(f"  line {f.lineno}, in {f.name}: {(f.line or '').strip()}")
    return "\n".join(parts), line


def load_strategy(path: str | Path, class_name: str | None = None) -> type[Strategy]:
    file = Path(path).resolve()
    if not file.is_file():
        raise ValueError(f"no such file: {path}")
    digest = hashlib.sha1(str(file).encode(), usedforsecurity=False).hexdigest()[:10]
    name = f"vt_strategy_{file.stem}_{digest}"
    spec = importlib.util.spec_from_file_location(name, file)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load {path} as Python")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return _pick(_strategies(module), str(path), class_name)
