#!/usr/bin/env python3
"""GAAC 搜索 MCP 服务器（stdio），可选兼容层：把赛事搜索包成 MCP 工具，给习惯用 MCP 的 Agent 框架用。

评测主路径不需要它：Agent 直接用 HTTP 调 $GAAC_SEARCH_URL 即可，运行器只在 --search-mcp 时才配置本服务器。
本服务器只把工具调用转成同样的 HTTP 请求发给计量网关，录制内容与直接调用相同，不能也不应该绕过计量网关。工具：

  gaac_web_search(query, max_results?)  → POST $GAAC_SEARCH_URL/v1/search（计量网关转为 GET /searxng/search）
  gaac_read_url(url)                    → POST $GAAC_SEARCH_URL/v1/read（计量网关转为 POST /agent-reach web read）

GAAC_SEARCH_URL 由运行器指向计量网关的 /s/<会话>/search 前缀，计量网关注入本队搜索 key 并逐次记账，
本进程不接触任何 key。工具名带 gaac_ 前缀，避免与框架内置的 web_search 同名而被跳过。

协议：MCP 2025-03-26，换行分隔的 JSON-RPC 2.0（initialize、tools/list、tools/call、ping）。只用标准库。

各框架的配置写法见 spec/GAAC-EVAL-SPEC-v1.md 第 6 章；运行器的 claude、codex、agy 驱动会自动写好。
"""
import json
import os
import sys
import urllib.error
import urllib.request

PROTOCOL = "2025-03-26"
TOOLS = [
    {"name": "gaac_web_search",
     "description": "Search the web through the GAAC search gateway. Returns titles, URLs and snippets.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Search query"},
         "max_results": {"type": "integer", "description": "Maximum number of results", "minimum": 1, "maximum": 20}},
         "required": ["query"]}},
    {"name": "gaac_read_url",
     "description": "Read the main text of a web page or PDF through the GAAC search gateway.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string", "description": "Absolute URL"}},
                     "required": ["url"]}},
]
ENDPOINT = {"gaac_web_search": "/v1/search", "gaac_read_url": "/v1/read"}


def call_gateway(name, args):
    base = os.environ.get("GAAC_SEARCH_URL", "").rstrip("/")
    if not base:
        return True, "GAAC_SEARCH_URL is not set; search is not available in this environment."
    body = {"query": args.get("query")} if name == "gaac_web_search" else {"url": args.get("url")}
    if name == "gaac_web_search" and args.get("max_results"):
        body["max_results"] = int(args["max_results"])
    req = urllib.request.Request(base + ENDPOINT[name], json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "User-Agent": "gaac-search-mcp/1"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return False, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return True, f"search gateway returned HTTP {e.code}: {e.read()[:500].decode('utf-8', 'replace')}"
    except OSError as e:
        return True, f"search gateway unreachable: {e}"


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:  # 通知（如 notifications/initialized）不回复
        return None
    if method == "initialize":
        ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "gaac-search", "version": "1.0.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        name = p.get("name")
        if name not in ENDPOINT:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        is_err, text = call_gateway(name, p.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}], "isError": is_err}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            out = handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
