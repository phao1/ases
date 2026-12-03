"""Run the paired v1/v2 context protocol stories offline."""

import subprocess
import sys
from pathlib import Path


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", "tests/test_protocol_replay.py", *sys.argv[1:]],
                                     cwd=root))
