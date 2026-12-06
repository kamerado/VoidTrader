"""Load a strategy class from a Python file.

The file is executed like any Python module, so only load strategies you wrote or
trust — the same as running ``python yourfile.py``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import sys
from pathlib import Path

from voidtrader.sdk.strategy import Strategy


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
    found = {
        obj.__name__: obj
        for obj in vars(module).values()
        if inspect.isclass(obj)
        and issubclass(obj, Strategy)
        and obj is not Strategy
        and obj.__module__ == name
    }
    if class_name is not None:
        if class_name not in found:
            have = ", ".join(found) or "none"
            raise ValueError(f"{path} has no strategy class {class_name!r} (found: {have})")
        return found[class_name]
    if not found:
        raise ValueError(f"{path} defines no Strategy subclass")
    if len(found) > 1:
        raise ValueError(f"{path} defines several strategies ({', '.join(found)}); pick one")
    return next(iter(found.values()))
