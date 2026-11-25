#!/usr/bin/env python3
"""Self-test MCP server, stdio: tool `echo` returns its `text`; tool `exit`
exits the server — a crash, as its client sees it. Its first stdout line is
no JSON-RPC: a banner, as some servers print."""
import json
import sys

TOOLS = [{"name": "echo", "description": "Return the text.",
          "inputSchema": {"type": "object",
                          "properties": {"text": {"type": "string"}},
                          "required": ["text"]}},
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
        text = params["arguments"].get("text", "")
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
    print(json.dumps(reply), flush=True)
