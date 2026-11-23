#!/usr/bin/env python3
"""One request to a stdio MCP server, its result printed as JSON — `rig
exec`'s MCP client.

Usage: mcp-call SERVER              tools/list: the tools
       mcp-call SERVER TOOL [ARGS]  tools/call; ARGS: a JSON object, default {}

SERVER: a name `rig exec --mcp` installed, or a path. Exit 1: the call
failed — a tool error (isError) or a JSON-RPC error.
"""
import json
import sys
from pathlib import Path

from runner import Mcp, McpServer

TOOLS = Path(__file__).resolve().parent.parent / "tools"


def main(argv):
    if not 1 <= len(argv) <= 3 or argv[0].startswith("-"):
        sys.exit((__doc__ or "").split("\n\n")[1])  # its Usage lines
    server = argv[0] if "/" in argv[0] else str(TOOLS / argv[0])
    try:
        client = Mcp(McpServer(command=server, args=[]))
    except (OSError, RuntimeError, ValueError) as e:
        sys.exit(f"mcp-call: {server}: {e}")
    try:
        if len(argv) == 1:
            print(json.dumps(client.tools, ensure_ascii=False))
            return 0
        args = json.loads(argv[2]) if len(argv) == 3 else {}
        try:
            result = client.request("tools/call",
                                    {"name": argv[1], "arguments": args})
        except RuntimeError as e:
            print(json.dumps({"error": str(e)}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result.get("isError") else 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
