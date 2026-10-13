# -*- coding: utf-8 -*-
"""fake MCP server(图像版, _verify 专用): 只有一个 echo_image 工具, 返回
固定的 1x1 PNG —— 确定性回放不允许真截图进 golden(M15 视觉链路测试用).
独立文件=不动 fake_mcp_server.py, m3_mcp 的 golden 免伤."""
import json
import sys

sys.stdout.reconfigure(encoding="utf-8")

# 1x1 透明 PNG(常量, 保证 golden 逐字节可复现)
PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
           "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

TOOLS = [{"name": "echo_image",
          "description": "返回一张固定的 1x1 PNG 图(测试用)",
          "inputSchema": {"type": "object",
                          "properties": {"text": {"type": "string"}},
                          "required": []}}]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    if "id" not in msg:
        continue  # notification
    method, mid = msg.get("method", ""), msg["id"]
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake-mcp-image", "version": "0.1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        result = {"content": [
                      {"type": "text", "text": "图来了: %s" % args.get("text", "")},
                      {"type": "image", "data": PNG_B64, "mimeType": "image/png"}],
                  "isError": False}
    elif method == "ping":
        result = {}
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                     "error": {"code": -32601, "message": method}})
                         + "\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result},
                                ensure_ascii=False) + "\n")
    sys.stdout.flush()
