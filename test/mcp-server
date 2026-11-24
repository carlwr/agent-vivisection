#!/usr/bin/env python3
"""Self-test MCP server, stdio: one tool, `echo`, returning its `text`."""
import json
import sys

TOOL = {"name": "echo", "description": "Return the text.",
        "inputSchema": {"type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"]}}


def result(method, params):
    """The method's result; None for an unknown method."""
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "echo", "version": "0"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        text = params["arguments"].get("text", "")
        return {"content": [{"type": "text", "text": text}]}
    return None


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
