"""Stdio MCP relay that the Claude client starts with an isolated interpreter, so it imports only the standard library.

Its arguments are the socket of the runner, which runs every tool, and the file of tool definitions.
"""
import json
import socket
import sys

REPLY_BYTES = 8 * 1024 * 1024


def call(path, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(path)
        connection.sendall(json.dumps(request).encode() + b"\n")
        data = bytearray()
        while not data.endswith(b"\n") and (chunk := connection.recv(65536)):
            data += chunk
            if len(data) > REPLY_BYTES:
                raise ValueError("Relay reply exceeds its byte limit")
    return json.loads(data)


def answer(path, tools, method, params):
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "qorqut-context", "version": "1"}}
    if method == "tools/list":
        return {"tools": tools}
    if method == "ping":
        return {}
    if method != "tools/call" or params.get("name") not in [tool["name"] for tool in tools]:
        return None
    try:
        reply = call(path, {"name": params["name"], "arguments": params.get("arguments") or {}})
        text, failed = reply["text"], not reply["ok"]
    except (OSError, ValueError, KeyError):
        text, failed = "The Context tool relay failed", True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def main(argv=None):
    path, definitions = (argv or sys.argv)[1:3]
    with open(definitions, encoding="utf-8") as handle:
        tools = [{name: item[name] for name in ("name", "description", "inputSchema")} for item in json.load(handle)]
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("id") is None:
            continue
        result = answer(path, tools, message.get("method"), message.get("params") or {})
        outcome = ({"error": {"code": -32601, "message": "Unsupported request"}} if result is None
                   else {"result": result})
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], **outcome}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
