"""A tiny MCP server on stdin/stdout with one tool that reads and one that writes."""
import json
import sys

TOOLS = [
    {"name": "list-events", "description": "查行程", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "delete-event", "description": "刪除行程", "inputSchema": {"type": "object"}, "annotations": {"destructiveHint": True}},
]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    else:
        result = {"content": [{"type": "text", "text": "今天沒有行程 <img src=x>"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
