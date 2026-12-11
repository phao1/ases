"""Entry point of the Linux runtime. The ASES sources are a zip archive appended to this executable."""

import os
import sys

# An absolute path keeps later imports working after a change of directory.
sys.path.insert(0, os.path.abspath(os.environ.get("STATICX_PROG_PATH") or sys.executable))

from ases.eval_agent import main  # noqa: E402

raise SystemExit(main())
