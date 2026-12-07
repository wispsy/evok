"""Invoke one trusted build hook in a single isolated interpreter."""

import importlib
import json
import sys
from pathlib import Path


def main():
    request, result = map(Path, sys.argv[1:])
    settings = json.loads(request.read_bytes())
    paths = tuple(Path(path) for path in settings["backend_path"])
    sys.path[:0] = list(map(str, paths))
    module, _, object_path = settings["backend"].partition(":")
    backend = importlib.import_module(module)
    if paths:
        origin = getattr(backend, "__file__", None)
        if origin is None or not any(Path(origin).resolve().is_relative_to(path) for path in paths):
            raise ImportError(f"Backend {module} must be imported from its declared backend-path")
    if object_path:
        for name in object_path.split("."):
            backend = getattr(backend, name)
    hook = getattr(backend, settings["hook"], None)
    value = hook(**settings["arguments"]) if hook is not None else None
    result.write_text(
        json.dumps({"implemented": hook is not None, "value": value}), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
