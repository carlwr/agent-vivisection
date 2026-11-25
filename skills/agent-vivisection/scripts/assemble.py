#!/usr/bin/env python3
"""A shim's raw trace dir (its VIVI_TRACE_DIR) as trace records, JSONL on
stdout — as `rig turn` makes a turn's trace.jsonl: for a shim run outside
the rig. Records: rig/lib/trace.schema.json; malformed ones skipped, each
warned of on stderr.

Usage: assemble.py TRACE_DIR > trace.jsonl
"""
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "rig" / "lib"
if sys.version_info < (3, 11):
    sys.exit(f"{Path(__file__).name}: needs Python 3.11+, "
             f"not {sys.version.split()[0]}")
sys.path.insert(0, str(LIB))  # the module below
import tracelog


def main(argv):
    if len(argv) != 1 or argv[0] in ("-h", "--help"):
        sys.exit(__doc__)
    trace_dir = Path(argv[0]).resolve()
    if not trace_dir.is_dir():
        sys.exit(f"assemble.py: not a dir: {argv[0]}")
    for record in tracelog.assemble(trace_dir):
        sys.stdout.buffer.write(tracelog.line(record))


if __name__ == "__main__":
    main(sys.argv[1:])
