#!/usr/bin/env python3
"""Self-test MCP server, stdio: tool `echo` returns its `text` — `raw`: its
reply line not UTF-8, `\\xff` after the text; tool `env` returns its env's
names, a line each; tool `exit` exits the server — a crash, as its client
sees it. Its first stdout line is no JSON-RPC: a banner, as some servers
print."""
import json
import os
import sys

TOOLS = [{"name": "echo", "description": "Return the text.",
          "inputSchema": {"type": "object",
                          "properties": {"text": {"type": "string"},
                                         "raw": {"type": "boolean"}},
                          "required": ["text"]}},
         {"name": "env", "description": "List the env's names.",
          "inputSchema": {"type": "object", "properties": {}}},
         {"name": "exit", "description": "Exit the server.",
          "inputSchema": {"type": "object", "properties": {}}}]


def result(method, params):
    """The method's result; None for an unknown method."""
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "echo", "version": "0"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        if params["name"] == "exit":
            sys.exit(3)
        if params["name"] == "env":
            text = "\n".join(sorted(os.environ))
            return {"content": [{"type": "text", "text": text}]}
        args = params["arguments"]
        text = args.get("text", "") + ("\udcff" if args.get("raw") else "")
        return {"content": [{"type": "text", "text": text}]}
    return None


print("echo server ready", flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:  # a notification
        continue
    method = msg.get("method")
    r = result(method, msg.get("params") or {})
    reply = {"jsonrpc": "2.0", "id": msg["id"]}
    if r is None:
        reply["error"] = {"code": -32601, "message": f"no method {method}"}
    else:
        reply["result"] = r
    line = json.dumps(reply, ensure_ascii=False)
    sys.stdout.buffer.write(line.encode("utf-8", "surrogateescape") + b"\n")
    sys.stdout.flush()
