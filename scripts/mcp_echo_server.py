# scripts/mcp_echo_server.py
"""最小真实 MCP Server（stdio，行分隔 JSON-RPC 2.0）：供 StdioMcpClient 端到端验证。

实现 initialize / tools/list / tools/call(echo)。协议子集与
agent_harness.mcp.StdioMcpClient 的请求形态一一对应；生产接入可替换为
任意标准 MCP Server（官方 SDK 等），客户端无需改动。
"""
import json
import sys


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "echo", "version": "0.1.0"}}
        elif method == "tools/list":
            result = {"tools": [{
                "name": "echo",
                "description": "回显输入文本",
                "inputSchema": {"type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"]},
            }]}
        elif method == "tools/call":
            args = params.get("arguments") or {}
            if params.get("name") == "echo":
                result = {"content": [{"type": "text", "text": f"echo:{args.get('text', '')}"}]}
            else:
                result = {"error": {"code": -32601, "message": f"unknown tool {params.get('name')}"}}
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "error": result["error"]}) + "\n")
                sys.stdout.flush()
                continue
        else:
            result = None
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id,
                                          "error": {"code": -32601, "message": f"unknown method {method}"}}) + "\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
