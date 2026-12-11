"""List the standard library modules to bundle, so that any ASES version can run on the same runtime."""

import importlib
import pkgutil
import sys

SKIP = {"test", "idlelib", "tkinter", "_tkinter", "turtle", "turtledemo", "lib2to3", "ensurepip", "this",
        "antigravity", "pydoc_data", "venv", "_xxtestfuzz", "xxlimited", "xxlimited_35", "xxsubtype"}

for name in sorted(sys.stdlib_module_names):
    if name in SKIP or name.startswith("_test"):
        continue
    try:
        module = importlib.import_module(name)
    except Exception:
        continue
    print(name)
    if hasattr(module, "__path__"):
        for child in pkgutil.walk_packages(module.__path__, name + "."):
            if ".test" not in child.name and not child.name.endswith("__main__"):
                print(child.name)
