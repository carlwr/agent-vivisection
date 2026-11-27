"""The host's Python floor — pyproject.toml's requires-python: tarfile's
data filter with its 2025 fixes, which the copy-out relies on (rig.py
extract). Imported first, by the rig's scripts and tests: on an older
Python, they exit naming it."""
import sys
from pathlib import Path

FLOOR = (3, 11, 13)

if sys.version_info < FLOOR:
    sys.exit(f"{Path(sys.argv[0]).name}: needs Python "
             f"{'.'.join(map(str, FLOOR))}+, not {sys.version.split()[0]}")
