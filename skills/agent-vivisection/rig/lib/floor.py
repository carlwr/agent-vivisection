"""The host's Python floor: 3.11+, its tarfile data filter with the 2025
fixes (gh-135034), which the copy-out relies on (rig.py extract). Probed,
not read off the version — distros backport them: they brought
os.path.ALLOW_MISSING, for tarfile's use. pyproject.toml's requires-python:
3.11 only. Imported first, by the rig's scripts and tests: on a Python
without them, they exit naming it."""
import os
import sys
from pathlib import Path

if sys.version_info < (3, 11) or not hasattr(os.path, "ALLOW_MISSING"):
    sys.exit(f"{Path(sys.argv[0]).name}: needs Python 3.11+ with the 2025 "
             "tarfile fixes (gh-135034) — 3.11.13+, 3.12.11+, 3.13.4+, "
             f"3.14+, or a distro's backport — not {sys.version.split()[0]}")
