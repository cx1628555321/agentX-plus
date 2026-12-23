#!/usr/bin/env python3
"""GAAC 无侵入计量网关：Agent 只改 base_url，不改代码。

兼容三种业界标准协议，请求原样转发到推理服务，逐请求记一行 JSONL：
  OpenAI Chat Completions  /v1/chat/completions、/v1/completions   （OPENAI_BASE_URL，如 OpenHands、Octos）
  OpenAI Responses         /v1/responses                           （OPENAI_BASE_URL，如 Codex）
  Anthropic Messages       /v1/messages                            （ANTHROPIC_BASE_URL，如 Claude Code）
Anthropic 协议的请求可经 --anthropic-upstream 转到单独的上游（例如 https://api.deepseek.com/anthropic），
其余转到 --upstream。协议记在 protocol 字段。字段名与 workload/reports/*/requests.jsonl 一致，
scorecard/tools/scorecard.py 的 gateway 测量源可直接读：

  id, request_id, upstream_request_id, kind, team, track, session_id, agent_id, path, model, stream,
  started_unix, http_status, status(ok/error/client_disconnected), ttft_s, tpot_s, e2e_s,
  input_tokens, output_tokens, cached_tokens, finish_reason, accounting(ok/incomplete), missing[]

对账口径：成功的模型请求必须由上游给出 prompt_tokens、completion_tokens、cached_tokens，
流式请求还须测到首字时间。任一项拿不到就记 accounting=incomplete 并在 missing 里列出字段名，
同时在 stderr 打红色告警；字段值保持 null，不补零、不估算。计量网关逐请求如实记录，不做跨请求推断：
部分上游在缓存零命中时只省略 cached_tokens，这种情况由运行器按前缀共享情况与同一运行或同一引擎的计量证据处理
（runner/gaac_stats.py 的 reconcile_cached_omission），全程没有 cached_tokens 的仍判对账缺项。

路由前缀（可叠加，顺序固定）：
  /s/<会话>/      会话号，记为 session_id（评测运行器按「题 × 轮」分配，即 trial_id）
  /t/<赛道>/      ppt、finance、deep-research，记为 track
  /search/<路径>  转发到赛事搜索服务（--search-upstream），由计量网关注入本队 key，记 kind=search，按会话全量录制：
                  原生端点 GET /searxng/search、GET /searxng/config、POST /agent-reach 原样转发（记 search_api，
                  Agent Reach 另记 channel、action 与 X-GAAC-Exit-Code，退出码非 0 记失败）；路径 key /k/<key>/ 被剥掉；
                  旧契约 POST /v1/search、POST /v1/read 已从现役服务下线，计量网关适配为 GET /searxng/search 与
                  POST /agent-reach（web read），回旧形状 JSON（记 compat，录制另存上游原始往返 upstream_exchange）
  /tool/<名>/<路径>  转发到 --tool-upstream <名>=<地址> 登记的外部 HTTP 数据或工具接口，记 kind=tool、tool=<名>；
                  key 取环境变量 GAAC_TOOL_KEY_<名的大写，- 换成 _>，由计量网关注入
会话与赛道由运行器写进 OPENAI_BASE_URL / ANTHROPIC_BASE_URL 的路由前缀决定，Agent 不需要加任何请求头。
（赛务手工部署单个计量网关时也可用 X-Session-Id、X-GAAC-Track、X-Agent-Id 请求头标注，均为可选。）

透明端口接管（--takeover HOST:PORT，可重复，配合 --session-registry FILE）：计量网关另在标准推理端口（如 127.0.0.1:8000）
监听，选手推理引擎改起在内部端口（如 18000，即 --upstream）。Agent 照常连 http://127.0.0.1:8000/v1，不带路由前缀、
不配代理、不改代码。没有 /s/<会话>/ 前缀也没有 X-Session-Id 的请求，计量网关按 TCP 对端查出发起连接的进程，再按运行器
写的登记表归到 trial（gaac_peer.py，每条连接查一次）；记 attribution=peer|sole|unattributed。路由前缀方式照常可用。

前缀块哈希：对请求的 system/instructions 与 tools（合为第 0 块）、messages/input 按消息边界逐条累积哈希（SHA-256 前 16 位）。哈希前先规范化：
递归剥离不进 token 流的 cache_control，Responses 顶层条目剥离 id/status，纯文本块列表折叠为字符串。逐块记 prefix_hashes
（累积哈希）与 prefix_bytes（规范化序列化的累积字节数，供归因按字节比例折算 token），并记 prefix_blocks（块数）、
prefix_shared_blocks（与本会话此前任一请求共享的最长前缀块数）、prefix_head_blocks（开头属于系统提示与工具表的块数，
跨会话前缀共享只统计越过这一段的部分）、prefix_seen_any_session（首块是否在其他会话出现过）。
用于对照引擎报告的 cached_tokens：kv_flags=["cache_hit_without_shared_prefix"] 表示上游报告了缓存命中，
但计量网关在全部会话里都没见过该请求的首块前缀（可能是预热、引擎侧跨租户复用或用量虚报，交 KV 零容忍用例复核）。
计量网关按消息边界而不是按 token 块计算，不依赖分词器；它是诊断信号，不单独作为判罚依据。

用量自洽检查：cached_tokens 大于 input_tokens、任一用量为负数或非整数时记 integrity_flags=["usage_inconsistent"]，
运行器据此把该次运行判为 integrity。

--capture DIR 时全量录制：每个请求（任何方法、任何路径）的请求行、请求头（鉴权头打码）、请求体与上游回复的
状态码、回复头、完整回复体（流式回复为原样 SSE 字节）按会话写到 DIR/<会话>.jsonl，一行一次往返（gaac-http-capture/1），
与 requests.jsonl 用 request_id 关联。评测运行器默认开启。录制只依赖 HTTP 代理本身，与 Agent 用不用 MCP 无关。

--bodies DIR 时另存请求体与回复（bodies/<id>.json、resp/<id>.json）与检索请求及回复（search/<id>.json），供轨迹审计
（trace_quality）在赛务侧离线计算工具调用签名与结果哈希；该目录只在赛务侧保存，不对外。

只用标准库。示例：
  python3 gaac_gateway.py --listen 0.0.0.0:18000 --upstream http://10.25.1.2:30000 \
      --team mini-team2 --log /data/gaac/gateway/mini-team2.jsonl \
      --search-upstream https://search-api.example --search-key "$GAAC_TEAM_SEARCH_KEY"
Agent 侧：OPENAI_BASE_URL=http://10.25.1.1:18000/t/finance/v1
          GAAC_SEARCH_URL=http://10.25.1.1:18000/search
          GAAC_TOOL_URL=http://10.25.1.1:18000/tool        （有 --tool-upstream 时）
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaac_peer  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "content-length", "host"}
TRACKS = {"ppt", "finance", "deep-research"}
MODEL_PATHS = ("/chat/completions", "/completions", "/messages", "/responses")
# 录制时打码的请求头：Agent 拿到的只是占位 key，但仍不把任何鉴权值写进录制文件
SECRET_HEADERS = {"authorization", "x-api-key", "proxy-authorization", "cookie", "set-cookie", "api-key", "x-goog-api-key"}

# 现役赛事搜索服务（search-api）的原生端点，经 /search 前缀原样转发、注入本队 key 并全量录制：
#   GET  /searxng/search  SearXNG 关键词检索（q、format=json|rss、engines、language、time_range、pageno）
#   GET  /searxng/config  SearXNG 启用的引擎与配置
#   POST /agent-reach     Agent Reach 命令（体 {"argv": [...]}，回 multipart/mixed 的 stdout、stderr 与 X-GAAC-Exit-Code）
# 旧契约 POST /v1/search、POST /v1/read 在现役服务上已不存在（404），计量网关把它们适配到上面的原生端点（见 compat_search）。
SEARCH_NATIVE = {"/searxng/search": "searxng", "/searxng/config": "searxng", "/agent-reach": "agent-reach"}
SEARCH_COMPAT = {"/v1/search": "searxng", "/v1/read": "agent-reach"}
PATH_KEY = re.compile(r"^/k/[^/?]*(?=/)")  # SearXNG 的路径 key（/k/<key>/searxng/...）：计量网关剥掉后改用本队 key
PATH_KEY_ANY = re.compile(r"(^|/search)/k/[^/?]*(?=/)")
COMPAT_MAX_RESULTS = 50
COMPAT_TIMEOUT = 120


def redact_path(path):
    """录制与日志里不留路径 key。"""
    return PATH_KEY_ANY.sub(r"\1/k/<redacted>", path)


def parse_multipart(ctype, data):
    """解析 Agent Reach 的 multipart/mixed 回复，返回 {部分名: 字节}；格式不符返回 None。"""
    m = re.search(r'boundary="?([^";]+)"?', ctype or "")
    if not m or not ctype.lower().startswith("multipart/"):
        return None
    sep = b"--" + m.group(1).encode()
    parts = {}
    for chunk in data.split(sep)[1:]:
        if chunk.startswith(b"--"):
            break
        head, _, body = chunk.lstrip(b"\r\n").partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', head)
        if name:
            parts[name.group(1).decode("ascii", "replace")] = body[:-2] if body.endswith(b"\r\n") else body
    return parts


def agent_reach_action(body):
    """从 {"argv": [...]} 取 channel 与 action，取不到返回 (None, None)。"""
    try:
        argv = json.loads(body or b"{}").get("argv")
    except (ValueError, AttributeError):
        return None, None
    if not isinstance(argv, list):
        return None, None
    words, skip = [], False
    for a in argv:  # 跳过 --flag 值（Agent Reach 的选项都带值，如 --timeout 5、--limit 3；--flag=值 写法不吞下一个）
        if skip or not isinstance(a, str):
            skip = False
            continue
        if a.startswith("-"):
            skip = "=" not in a
            continue
        words.append(a)
    return (words[0] if words else None), (words[1] if len(words) > 1 else None)


def compat_search_request(req):
    """POST /v1/search 的 JSON 体 → GET /searxng/search 的查询串；返回 (查询串, 条数上限) 或抛 ValueError。"""
    from urllib.parse import urlencode
    q = req.get("query") if isinstance(req.get("query"), str) else req.get("q")
    if not isinstance(q, str) or not q.strip():
        raise ValueError("query is required")
    n = req.get("max_results", req.get("limit", 10))
    try:
        n = max(1, min(COMPAT_MAX_RESULTS, int(n)))
    except (TypeError, ValueError):
        raise ValueError("max_results must be an integer")
    params = [("q", q), ("format", "json")]
    for k in ("engines", "categories", "language", "time_range", "pageno", "safesearch"):
        v = req.get(k)
        if v is None:
            continue
        params.append((k, ",".join(map(str, v)) if isinstance(v, list) else str(v)))
    return urlencode(params), n


def compat_search_response(req_q, n, data):
    """SearXNG 原生 JSON → 旧 /v1/search 形状：results[] 含 title、url、snippet。"""
    obj = json.loads(data)
    results = []
    for r in obj.get("results") or []:
        if not isinstance(r, dict) or not r.get("url"):
            continue
        results.append({"title": r.get("title") or "", "url": r["url"], "snippet": r.get("content") or "",
                        "engine": r.get("engine"), "engines": r.get("engines") or [],
                        "published_at": r.get("publishedDate")})
        if len(results) >= n:
            break
    return {"query": obj.get("query", req_q), "results": results, "backend": "searxng",
            "upstream_endpoint": "GET /searxng/search",
            "unresponsive_engines": obj.get("unresponsive_engines") or []}


def compat_read_response(url, max_chars, ctype, data, exit_code):
    """Agent Reach `web read` 的 multipart 回复 → 旧 /v1/read 形状；返回 (HTTP 状态, JSON 对象)。"""
    parts = parse_multipart(ctype, data)
    if parts is None or "stdout" not in parts:
        return 502, {"error": {"message": "agent-reach reply is not multipart stdout/stderr", "type": "gateway"}}
    try:
        out = json.loads(parts["stdout"] or b"null")
    except ValueError:
        out = None
    if not isinstance(out, dict):
        return 502, {"error": {"message": "agent-reach stdout is not JSON", "type": "gateway",
                               "exit_code": exit_code, "stderr": parts.get("stderr", b"")[:500].decode("utf-8", "replace")}}
    items = [i for i in out.get("items") or [] if isinstance(i, dict)]
    if not out.get("ok") or not items or (exit_code not in (None, "0")):
        err = out.get("error") if isinstance(out.get("error"), dict) else {"message": str(out.get("error") or "read failed")}
        return 422, {"error": {**err, "type": "upstream"}, "url": url, "backend": out.get("backend"),
                     "exit_code": exit_code, "upstream_endpoint": "POST /agent-reach web read"}
    item = items[0]
    text = item.get("text") or ""
    truncated = bool(max_chars) and len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    return 200, {"url": url, "final_url": item.get("url") or url, "title": item.get("title") or "",
                 "text": text, "content": text, "published_at": item.get("published_at"),
                 "truncated": truncated, "backend": out.get("backend"),
                 "upstream_endpoint": "POST /agent-reach web read"}


def protocol_of(path):
    p = path.split("?")[0].rstrip("/")
    if p.endswith("/messages"):
        return "anthropic-messages"
    if p.endswith("/responses"):
        return "openai-responses"
    return "openai-chat"


def prompt_items(req):
    """三种协议的提示前缀：（系统提示 + 工具表）头块 + 消息序列，用于前缀块哈希。
    工具定义会渲染进提示开头：Agent 中途增删工具（MCP 动态加载、延迟加载工具）会让引擎缓存从开头起失效，
    所以工具表与系统提示合为第 0 块参与哈希（同样经 normalize_item 规范化、剥 cache_control、键排序）。"""
    head = req.get("system") if "system" in req else req.get("instructions")
    items = req.get("messages")
    if items is None:
        items = req.get("input")
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    if not isinstance(items, list):
        return None
    tools = req.get("tools")
    # 消息序列开头连续的 system / developer 消息（OpenAI Chat / Responses）一并收入头块，无论顶层是否已有 system/instructions
    # （Codex Responses 常见「顶层 instructions + 开头 developer」）：头块数恒为 0 或 1
    lead = 0
    while lead < len(items) and isinstance(items[lead], dict) and items[lead].get("role") in ("system", "developer"):
        lead += 1
    if lead:
        head = ([head] if head else []) + items[:lead]
        items = items[lead:]
    # 系统提示与工具表合成同一个第 0 头块：Anthropic Messages 把 tools 渲染在 system 之前，分成先后两块会在工具表变更时
    # 误判 system 仍共享；合块后任一变化都从第 0 块断开、归 Agent，与协议的渲染顺序无关
    hb = {k: v for k, v in (("system", head), ("tools", tools)) if v}
    return ([hb] if hb else []) + items



def head_blocks(items):
    """头块（系统提示 + 工具表，prompt_items 已合为第 0 块）的块数，恒为 0 或 1：跨会话共享这一段是多租户的真实情况，越过它的共享才值得报告。"""
    return 1 if items and isinstance(items[0], dict) and set(items[0]) <= {"system", "tools"} else 0

# 不进 token 流的元数据字段：哈希前递归剥离，避免 Claude Code 型 cache_control 标记移动被误判为前缀改写
META_KEYS = {"cache_control"}
# OpenAI Responses 输入条目上的服务端标识，不进 token 流
RESPONSES_ITEM_META = {"id", "status"}


def normalize_item(x, top=True):
    """规范化一条前缀条目：递归剥离 META_KEYS；Responses 顶层条目另剥 id/status；
    全部是纯文本块的 content 列表折叠为字符串（与字符串写法进入同一 token 流）。"""
    if isinstance(x, dict):
        out = {k: normalize_item(v, False) for k, v in x.items()
               if k not in META_KEYS and not (top and k in RESPONSES_ITEM_META and "type" in x)}
        c = out.get("content")
        if isinstance(c, list) and c and all(isinstance(b, dict) and set(b) <= {"type", "text"}
                                             and b.get("type") in ("text", "input_text", "output_text") for b in c):
            out["content"] = "".join(b.get("text") or "" for b in c)
        return out
    if isinstance(x, list):
        return [normalize_item(v, False) for v in x]
    return x


class PrefixIndex:
    """按消息边界累积哈希（先规范化），记录每个会话见过的前缀块。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.by_session = {}
        self.first_block = {}

    @staticmethod
    def blocks(messages, with_bytes=False):
        """逐条累积哈希（SHA-256 前 16 位）；with_bytes 时另返回规范化序列化的累积字节数。"""
        h, out, nbytes, total = hashlib.sha256(), [], [], 0
        for m in messages:
            b = json.dumps(normalize_item(m), ensure_ascii=False, sort_keys=True).encode()
            h.update(b)
            total += len(b)
            out.append(h.hexdigest()[:16])
            nbytes.append(total)
        return (out, nbytes) if with_bytes else out

    def observe(self, session, blocks):
        with self.lock:
            seen = self.by_session.setdefault(session, set())
            shared = 0
            for i, b in enumerate(blocks):
                if b in seen:
                    shared = i + 1
            others = self.first_block.get(blocks[0], set()) - {session} if blocks else set()
            any_prior = bool(blocks) and (blocks[0] in seen or bool(others))
            seen.update(blocks)
            if blocks:
                self.first_block.setdefault(blocks[0], set()).add(session)
            return shared, bool(others), any_prior


def usage_consistent(rec):
    vals = [rec.get(k) for k in ("input_tokens", "output_tokens", "cached_tokens")]
    if any(v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0) for v in vals):
        return False
    i, c = rec.get("input_tokens"), rec.get("cached_tokens")
    return not (i is not None and c is not None and c > i)


class Log:
    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8", buffering=1)
        self.lock = threading.Lock()

    def write(self, rec):
        with self.lock:
            self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def body_field(data):
    """录制用的消息体：能按 UTF-8 解码就存文本，否则存 base64，保证原样可还原。"""
    data = data or b""
    try:
        return {"body": data.decode("utf-8"), "body_encoding": "utf-8", "bytes": len(data)}
    except UnicodeDecodeError:
        return {"body": base64.b64encode(data).decode("ascii"), "body_encoding": "base64", "bytes": len(data)}


def redact_headers(items):
    return {k: ("<redacted>" if k.lower() in SECRET_HEADERS else v) for k, v in items}


class Capture:
    """全量录制：按会话（trial_id）分文件，每次往返追加一行。会话为空时写 _unscoped.jsonl。"""

    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        os.makedirs(root, exist_ok=True)

    def path_for(self, session):
        name = re.sub(r"[^A-Za-z0-9._-]", "_", session or "") or "_unscoped"
        return os.path.join(self.root, name + ".jsonl")

    def write(self, rec):
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self.lock:
            with open(self.path_for(rec.get("session_id")), "a", encoding="utf-8") as f:
                f.write(line)


def usage_from(obj, acc, protocol="openai-chat"):
    """累积三种协议的 usage 字段；上游没给的字段保持缺失，不补零。"""
    u = obj.get("usage") or {}
    if not u and obj.get("type") == "message_start":
        u = (obj.get("message") or {}).get("usage") or {}
    if not u and isinstance(obj.get("response"), dict):  # Responses 流式：response.completed 事件
        u = obj["response"].get("usage") or {}
    if protocol == "openai-responses":
        if "input_tokens" in u:  # Responses：input_tokens 已含缓存命中，命中数在 input_tokens_details
            acc["input_tokens"] = u.get("input_tokens")
            details = u.get("input_tokens_details") or {}
            if details.get("cached_tokens") is not None:
                acc["cached_tokens"] = details["cached_tokens"]
        if "output_tokens" in u:
            acc["output_tokens"] = u.get("output_tokens")
        return
    if "prompt_tokens" in u:
        acc["input_tokens"] = u.get("prompt_tokens")
        details = u.get("prompt_tokens_details") or {}
        if details.get("cached_tokens") is not None:
            acc["cached_tokens"] = details["cached_tokens"]
        elif u.get("prompt_cache_hit_tokens") is not None:  # DeepSeek 官方字段
            acc["cached_tokens"] = u["prompt_cache_hit_tokens"]
    if "completion_tokens" in u:
        acc["output_tokens"] = u.get("completion_tokens")
    if "input_tokens" in u:  # Anthropic：input_tokens 不含缓存读写，逻辑输入要加回
        acc["input_tokens"] = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        if u.get("cache_read_input_tokens") is not None:
            acc["cached_tokens"] = u["cache_read_input_tokens"]
    if "output_tokens" in u:
        acc["output_tokens"] = u.get("output_tokens")


def _chunk_output_tokens_from_event(obj):
    """从单个 SSE 事件提取可核验的分块输出 Token 数（logprobs / token_ids），无法核验返回 (None, None)。"""
    total = 0
    src = None
    saw_choice = False
    for ch in obj.get("choices") or []:
        saw_choice = True
        lp = ch.get("logprobs")
        if isinstance(lp, dict):
            toks = lp.get("tokens")
            if isinstance(toks, list) and toks:
                total += len(toks)
                src = src or "logprobs"
                continue
            content = lp.get("content")
            if isinstance(content, list) and content:
                total += len(content)
                src = src or "logprobs"
                continue
        tids = ch.get("token_ids")
        if isinstance(tids, list) and tids:
            total += len(tids)
            src = src or "token_ids"
            continue
        return None, None
    return (total, src) if saw_choice and total > 0 else (None, None)


def _event_cum_output_tokens(obj):
    """提取单个 SSE 事件携带的累计输出 Token 数（非最终补发块）。"""
    u = obj.get("usage")
    if isinstance(u, dict):
        for k in ("completion_tokens", "output_tokens"):
            v = u.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
                return v
    return None


def absorb_delta(obj, out):
    """流式块：判断是否带内容，并把文本与工具调用拼回完整回复（供 --bodies 存档）。"""
    got = False
    for ch in obj.get("choices") or []:
        d = ch.get("delta") or {}
        if d.get("content") or d.get("reasoning_content") or d.get("tool_calls") or ch.get("text"):
            got = True
        out["content"] += d.get("content") or ch.get("text") or ""
        for tc in d.get("tool_calls") or []:
            slot = out["tool_calls"].setdefault(tc.get("index", 0), {"id": None, "function": {"name": "", "arguments": ""}})
            slot["id"] = tc.get("id") or slot["id"]
            fn = tc.get("function") or {}
            slot["function"]["name"] += fn.get("name") or ""
            slot["function"]["arguments"] += fn.get("arguments") or ""
        if ch.get("finish_reason"):
            out["finish"] = ch["finish_reason"]
    typ = obj.get("type") or ""
    if typ == "content_block_start" and (obj.get("content_block") or {}).get("type") == "tool_use":
        cb = obj["content_block"]
        out["tool_calls"][obj.get("index", len(out["tool_calls"]))] = {"id": cb.get("id"), "function": {"name": cb.get("name") or "", "arguments": ""}}
    if typ == "content_block_delta":
        got = True
        d = obj.get("delta") or {}
        out["content"] += d.get("text") or ""
        if d.get("type") == "input_json_delta" and obj.get("index") in out["tool_calls"]:
            out["tool_calls"][obj["index"]]["function"]["arguments"] += d.get("partial_json") or ""
    if typ == "message_delta":
        out["finish"] = (obj.get("delta") or {}).get("stop_reason")
    if typ.startswith("response.") and typ.endswith(".delta"):  # Responses：文本、推理、函数参数增量
        got = True
        if typ == "response.output_text.delta":
            out["content"] += obj.get("delta") or ""
    if typ == "response.output_item.done" and (obj.get("item") or {}).get("type") == "function_call":
        it = obj["item"]
        out["tool_calls"][len(out["tool_calls"])] = {"id": it.get("call_id"), "function": {
            "name": it.get("name") or "", "arguments": it.get("arguments") or ""}}
    if typ in ("response.completed", "response.incomplete", "response.failed"):
        out["finish"] = (obj.get("response") or {}).get("status")
    return got


def responses_output(obj, out):
    """Responses 非流式回复：拼回文本与函数调用。"""
    for it in obj.get("output") or []:
        if it.get("type") == "message":
            out["content"] += "".join(c.get("text") or "" for c in it.get("content") or [] if isinstance(c, dict))
        elif it.get("type") == "function_call":
            out["tool_calls"][len(out["tool_calls"])] = {"id": it.get("call_id"), "function": {
                "name": it.get("name") or "", "arguments": it.get("arguments") or ""}}
    out["finish"] = obj.get("status")


def red(msg):
    tty = sys.stderr.isatty()
    sys.stderr.write(("\033[1;31m%s\033[0m\n" if tty else "%s\n") % msg)
    sys.stderr.flush()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    cfg = None
    log = None
    prefixes = PrefixIndex()

    def log_message(self, *a):
        pass

    capture = None

    def do_GET(self):
        self.proxy(b"")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.proxy(self.rfile.read(n) if n else b"")

    do_PUT = do_PATCH = do_DELETE = do_POST

    def do_HEAD(self):
        self.proxy(b"")

    def route(self):
        path = self.path
        session, track = self.headers.get("X-Session-Id"), self.headers.get("X-GAAC-Track")
        parts = path.split("/", 3)
        if len(parts) >= 3 and parts[1] == "s" and parts[2]:
            session, path = parts[2], "/" + (parts[3] if len(parts) > 3 else "")
            parts = path.split("/", 3)
        if len(parts) >= 3 and parts[1] == "t" and parts[2] in TRACKS:
            track, path = parts[2], "/" + (parts[3] if len(parts) > 3 else "")
        self._attribution = None
        if session is None and self.cfg.session_registry:
            if not hasattr(self, "_peer"):  # Handler 一条连接一个实例：每条连接只查一次
                self._peer = gaac_peer.attribute(self.client_address[0], self.client_address[1],
                                                 self.server.server_address[1], self.cfg.session_registry)
            session, peer_track, self._attribution = self._peer
            track = track or peer_track
        kind, tool = "other", None
        if path == "/search" or path.startswith("/search/") or path.startswith("/search?"):
            kind, path = "search", path[len("/search"):] or "/"
            path = PATH_KEY.sub("", path)  # 选手不持 key：路径 key 一律剥掉，统一注入本队 key
        elif path.startswith("/tool/"):
            name, _, rest = path[len("/tool/"):].partition("/")
            name, q, query = name.partition("?")
            kind, tool, path = "tool", name, "/" + rest + (q + query if q else "")
        elif path.split("?")[0].endswith(MODEL_PATHS):
            kind = "model"
        return kind, session, track, path, tool

    def proxy(self, body):
        cfg = self.cfg
        kind, session, track, path, tool = self.route()
        rid = str(uuid.uuid4())
        self._cap = {"request_id": rid, "body": body, "resp_status": None, "resp_headers": [], "resp_body": []}
        rec = {"id": rid, "request_id": rid, "upstream_request_id": None, "kind": kind, "team": cfg.team,
               "track": track or "all", "session_id": session, "agent_id": self.headers.get("X-Agent-Id"),
               "path": path.split("?")[0], "model": None, "stream": False, "started_unix": time.time(),
               "http_status": None, "status": "error", "ttft_s": None, "tpot_s": None, "e2e_s": None,
               "input_tokens": None, "output_tokens": None, "cached_tokens": None, "finish_reason": None,
               "protocol": protocol_of(path) if kind == "model" else None, "integrity_flags": [], "kv_flags": []}
        if tool is not None:
            rec["tool"] = tool
        if getattr(self, "_attribution", None):
            rec["attribution"] = self._attribution
        if kind == "search" and not cfg.search_up:
            return self.reply_error(rec, 404, "search upstream not configured")
        if kind == "search":
            sub = rec["path"].rstrip("/") or "/"
            rec["search_api"] = SEARCH_NATIVE.get(sub) or SEARCH_COMPAT.get(sub) or "passthrough"
            if sub == "/agent-reach":
                rec["channel"], rec["action"] = agent_reach_action(body)
            if sub in SEARCH_COMPAT:
                return self.compat_search(rec, sub, body)
        if kind == "tool" and tool not in cfg.tool_ups:
            return self.reply_error(rec, 404, f"tool upstream '{tool}' not configured")
        if kind == "model" and body and self.command == "POST":
            try:
                req = json.loads(body)
                rec["model"], rec["stream"] = req.get("model"), bool(req.get("stream"))
                items = prompt_items(req)
                if items is not None:
                    blocks, nbytes = self.prefixes.blocks(items, with_bytes=True)
                    shared, other, any_prior = self.prefixes.observe(session, blocks)
                    rec.update(prefix_blocks=len(blocks), prefix_hashes=blocks, prefix_bytes=nbytes, prefix_shared_blocks=shared,
                               prefix_head_blocks=head_blocks(items), prefix_seen_any_session=other, _prefix_prior=any_prior)
                if rec["stream"] and cfg.include_usage and rec["protocol"] == "openai-chat":
                    so = req.setdefault("stream_options", {})
                    if "include_usage" not in so:
                        so["include_usage"] = True
                        body = json.dumps(req).encode()
            except ValueError:
                pass
        if kind == "model" and cfg.bodies and body:
            with open(os.path.join(cfg.bodies, "bodies", rid + ".json"), "wb") as f:
                f.write(body)
        # 去掉 Accept-Encoding：上游压缩（gzip、br）后计量网关无法逐块解析 SSE 用量与首字时间，统一要求明文回复
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP and k.lower() not in ("x-session-id", "accept-encoding")}
        headers["Accept-Encoding"] = "identity"
        headers["Content-Length"] = str(len(body))
        headers["X-Request-Id"] = rid
        if kind == "search":
            u, key = cfg.search_up, cfg.search_key
        elif kind == "tool":
            u, key = cfg.tool_ups[tool], cfg.tool_keys.get(tool)
        elif rec["protocol"] == "anthropic-messages" and cfg.anthropic_up:
            u, key = cfg.anthropic_up, cfg.anthropic_key or cfg.upstream_key
        else:
            u, key = cfg.up, cfg.upstream_key
        if key:
            headers = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "x-api-key")}
            headers["Authorization"] = f"Bearer {key}"
            if rec["protocol"] == "anthropic-messages":
                headers["x-api-key"] = key
        t0 = time.monotonic()
        conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(
            u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=cfg.timeout)
        first = last = None
        acc = {}
        chunk_meta = {"first_usage_tok": None, "last_usage_tok": None,
                      "lp_first_tok": None, "lp_total_tok": 0, "lp_complete": True, "lp_source": None, "chunks": 0}
        resp_out = {"content": "", "tool_calls": {}, "finish": None}
        side = "upstream"  # 连接错误发生在哪一侧：读上游时为 upstream，写回 Agent 时为 client
        try:
            conn.request(self.command, (u.path.rstrip("/") + path) if u.path else path, body=body or None, headers=headers)
            resp = conn.getresponse()
            rec["http_status"] = resp.status
            rec["upstream_request_id"] = resp.getheader("x-request-id")
            self._cap["resp_status"], self._cap["resp_headers"] = resp.status, resp.getheaders()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            ctype = resp.getheader("Content-Type", "")
            if "text/event-stream" in ctype:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while True:
                    side = "upstream"
                    line = resp.readline()
                    if not line:
                        break
                    self._cap["resp_body"].append(line)
                    s = line.strip()
                    if s.startswith(b"data:") and s[5:].strip() not in (b"", b"[DONE]"):
                        try:
                            obj = json.loads(s[5:])
                            usage_from(obj, acc, rec["protocol"])
                            rec["upstream_request_id"] = rec["upstream_request_id"] or obj.get("id")
                            if absorb_delta(obj, resp_out):
                                now = time.monotonic()
                                is_first = first is None
                                first = first or now
                                last = now
                                chunk_meta["chunks"] += 1
                                cum_out = _event_cum_output_tokens(obj)
                                if cum_out is not None:
                                    if is_first:
                                        chunk_meta["first_usage_tok"] = cum_out
                                    chunk_meta["last_usage_tok"] = cum_out
                                ck_cnt, ck_src = _chunk_output_tokens_from_event(obj)
                                if ck_cnt is not None:
                                    if is_first:
                                        chunk_meta["lp_first_tok"] = ck_cnt
                                    chunk_meta["lp_total_tok"] += ck_cnt
                                    chunk_meta["lp_source"] = chunk_meta["lp_source"] or ck_src
                                else:
                                    chunk_meta["lp_complete"] = False
                        except ValueError:
                            pass
                    side = "client"
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                    self.wfile.flush()
                side = "client"
                self.wfile.write(b"0\r\n\r\n")
                rec["finish_reason"] = resp_out["finish"]
            else:
                data = resp.read()
                self._cap["resp_body"].append(data)
                first = last = time.monotonic()
                self.send_header("Content-Length", str(len(data)))
                if rec["kind"] in ("search", "tool") and cfg.bodies:  # 检索与外部工具留痕：判定报告引文是否真的检索或读取过
                    with open(os.path.join(cfg.bodies, "search", rid + ".json"), "w", encoding="utf-8") as f:
                        json.dump({"path": rec["path"], "status": resp.status, "search_api": rec.get("search_api"),
                                   "action": rec.get("action"), "request": body.decode("utf-8", "replace"),
                                   "response": data.decode("utf-8", "replace")}, f, ensure_ascii=False)
                side = "client"
                self.end_headers()
                self.wfile.write(data)
                try:
                    obj = json.loads(data)
                    if isinstance(obj, dict):
                        usage_from(obj, acc, rec["protocol"])
                        rec["upstream_request_id"] = rec["upstream_request_id"] or obj.get("request_id") or obj.get("id")
                        if rec["protocol"] == "openai-responses":
                            responses_output(obj, resp_out)
                            rec["finish_reason"] = resp_out["finish"]
                        elif rec["protocol"] == "anthropic-messages":
                            blocks = [c for c in obj.get("content") or [] if isinstance(c, dict)]
                            resp_out["content"] = "".join(c.get("text") or "" for c in blocks if c.get("type") == "text")
                            resp_out["tool_calls"] = dict(enumerate(
                                {"id": c.get("id"), "function": {"name": c.get("name"), "arguments": json.dumps(c.get("input"), ensure_ascii=False)}}
                                for c in blocks if c.get("type") == "tool_use"))
                            rec["finish_reason"] = obj.get("stop_reason")
                        else:
                            ch = (obj.get("choices") or [{}])[0]
                            msg = ch.get("message") or {}
                            rec["finish_reason"] = ch.get("finish_reason") or obj.get("stop_reason")
                            resp_out["content"] = msg.get("content") or ""
                            resp_out["tool_calls"] = dict(enumerate(msg.get("tool_calls") or []))
                except ValueError:
                    pass
            rec["status"] = "ok" if 200 <= resp.status < 300 else "error"
            exit_code = resp.getheader("X-GAAC-Exit-Code")
            if kind == "search" and exit_code is not None:  # Agent Reach 命令失败时 HTTP 仍为 200，以退出码为准
                rec["exit_code"] = exit_code
                if exit_code != "0" and rec["status"] == "ok":
                    rec["status"], rec["error"] = "error", f"agent-reach exit code {exit_code}"
        except (BrokenPipeError, ConnectionResetError) as e:
            if side == "client":
                rec["status"] = "client_disconnected"
            else:  # 上游断连：记失败，响应头未发出时回 502
                rec["status"], rec["error"] = "error", f"upstream {type(e).__name__}: {e}"[:300]
                if rec["http_status"] is None:
                    self.send_json(502, {"error": {"message": "gateway upstream error", "type": "gateway"}})
        except Exception as e:  # 上游不可达、超时或流中断：响应头未发出时回 502，记一行失败
            rec["status"], rec["error"] = "error", f"{type(e).__name__}: {e}"[:300]
            if rec["http_status"] is None:
                self.send_json(502, {"error": {"message": "gateway upstream error", "type": "gateway"}})
        finally:
            conn.close()
            self.finish_record(rec, t0, first, last, acc, resp_out, chunk_meta)

    def finish_record(self, rec, t0, first, last, acc, resp_out, chunk_meta=None):
        rec["e2e_s"] = round(time.monotonic() - t0, 6)
        if first is not None and rec["stream"] and rec["status"] == "ok":
            rec["ttft_s"] = round(first - t0, 6)
            rec["first_output_chunk_s"] = round(first - t0, 6)
            rec["last_output_chunk_s"] = round(last - t0, 6)
            out = acc.get("output_tokens") or 0
            if out > 1 and last > first:
                rec["tpot_s"] = round((last - first) / (out - 1), 6)
            rec["tpot_s_is_approx"] = True
            cm = chunk_meta or {}
            final_out = acc.get("output_tokens")
            final_ok = isinstance(final_out, int) and not isinstance(final_out, bool) and final_out >= 0
            f_tok = l_tok = src = None
            fu, lu = cm.get("first_usage_tok"), cm.get("last_usage_tok")
            if isinstance(fu, int) and fu >= 1 and isinstance(lu, int) and lu >= fu:
                if not final_ok or lu <= final_out:
                    f_tok, l_tok, src = fu, lu, "chunk_usage"
            if f_tok is None and cm.get("lp_complete") and cm.get("chunks") and isinstance(cm.get("lp_first_tok"), int) and cm["lp_first_tok"] >= 1:
                lt = cm.get("lp_total_tok", 0)
                if lt >= cm["lp_first_tok"] and (not final_ok or lt <= final_out):
                    f_tok, l_tok, src = cm["lp_first_tok"], lt, cm.get("lp_source") or "logprobs"
            rec["first_chunk_output_tokens"] = f_tok
            rec["last_chunk_output_tokens"] = l_tok
            if f_tok is None or l_tok is None:
                rec["output_tokens_after_first_chunk"] = None
                rec["tpot_exact_s"] = None
                rec["tpot_exact_quality"] = "unmeasurable"
                rec["tpot_exact_source"] = None
            else:
                delta = l_tok - f_tok
                rec["output_tokens_after_first_chunk"] = delta
                rec["tpot_exact_source"] = src
                if delta <= 0:
                    rec["tpot_exact_s"] = None
                    rec["tpot_exact_quality"] = "insufficient_tokens"
                elif last >= first:
                    rec["tpot_exact_s"] = round((last - first) / delta, 6)
                    rec["tpot_exact_quality"] = "exact"
                else:
                    rec["tpot_exact_s"] = None
                    rec["tpot_exact_quality"] = "unmeasurable"
        rec.update({k: acc.get(k) for k in ("input_tokens", "output_tokens", "cached_tokens")})
        prior = rec.pop("_prefix_prior", None)
        if rec["kind"] == "model" and rec["status"] == "ok":
            if not usage_consistent(rec):
                rec["integrity_flags"].append("usage_inconsistent")
                red(f"[gaac-gateway 用量自洽失败] session={rec['session_id']} request_id={rec['request_id']} "
                    f"input={rec['input_tokens']} cached={rec['cached_tokens']} output={rec['output_tokens']}")
            if prior is False and (rec.get("cached_tokens") or 0) > 0:
                rec["kv_flags"].append("cache_hit_without_shared_prefix")
        if rec["kind"] == "model" and rec["status"] == "ok":
            need = ["input_tokens", "output_tokens", "cached_tokens"] + (["ttft_s"] if rec["stream"] else [])
            rec["missing"] = [k for k in need if rec[k] is None]
            rec["accounting"] = "incomplete" if rec["missing"] else "ok"
            if rec["missing"]:
                red(f"[gaac-gateway 对账缺项] team={rec['team']} session={rec['session_id']} request_id={rec['request_id']} "
                    f"model={rec['model']} 缺 {','.join(rec['missing'])}（上游未提供，已记 null，不补零）")
            if self.cfg.bodies:
                calls = [resp_out["tool_calls"][i] for i in sorted(resp_out["tool_calls"])]
                with open(os.path.join(self.cfg.bodies, "resp", rec["id"] + ".json"), "w", encoding="utf-8") as f:
                    json.dump({"content": resp_out["content"], "tool_calls": calls}, f, ensure_ascii=False)
        # 全量记账：任何方法、任何路径都记一行（GET /v1/models、/metrics 等记 kind=other，不进推理指标）
        self.log.write(rec)
        self.write_capture(rec)

    def write_capture(self, rec):
        if not self.capture:
            return
        cap = getattr(self, "_cap", None) or {"body": b"", "resp_status": None, "resp_headers": [], "resp_body": []}
        self.capture.write({
            "schema": "gaac-http-capture/1", "request_id": rec["request_id"], "session_id": rec["session_id"],
            "track": rec["track"], "team": rec["team"], "kind": rec["kind"], "tool": rec.get("tool"),
            "protocol": rec.get("protocol"), "started_unix": rec["started_unix"],
            "ended_unix": round(rec["started_unix"] + (rec.get("e2e_s") or 0.0), 6),
            "status": rec["status"], "error": rec.get("error"),
            "search_api": rec.get("search_api"), "compat": rec.get("compat"),
            "request": {"method": self.command, "path": redact_path(self.path), "upstream_path": rec["path"],
                        "headers": redact_headers(self.headers.items()), **body_field(cap["body"])},
            "response": {"status": cap["resp_status"] if cap["resp_status"] is not None else rec.get("http_status"),
                         "headers": redact_headers(cap["resp_headers"]),
                         **body_field(b"".join(cap["resp_body"]) or cap.get("reply", b""))},
            **({"upstream_exchange": cap["upstream"]} if cap.get("upstream") else {}),
        })

    def compat_search(self, rec, sub, body):
        """旧契约适配：POST /v1/search → GET /searxng/search；POST /v1/read → POST /agent-reach（web read）。
        Agent 拿到旧形状的 JSON；录制同时保留 Agent 看到的回复与上游原始往返（upstream_exchange），
        上游的签名回执改名为 X-GAAC-Upstream-Trace 回给 Agent（回执签的是上游原始字节，可用录制里的原始回复验签）。"""
        cfg = self.cfg
        rec["compat"] = sub.lstrip("/")
        t0 = time.monotonic()
        try:
            req = json.loads(body or b"{}")
            if not isinstance(req, dict):
                raise ValueError("JSON object body is required")
            if sub == "/v1/search":
                qs, n = compat_search_request(req)
                method, up_path, up_body = "GET", "/searxng/search?" + qs, b""
                ctype = None
            else:
                url = req.get("url")
                if not isinstance(url, str) or not re.match(r"^https?://", url):
                    raise ValueError("url must be an absolute http(s) URL")
                max_chars = req.get("max_chars")
                max_chars = int(max_chars) if max_chars not in (None, "") else None
                method, up_path = "POST", "/agent-reach"
                up_body = json.dumps({"argv": ["web", "read", url]}).encode()
                ctype = "application/json"
                rec["channel"], rec["action"] = "web", "read"
        except (ValueError, TypeError) as e:
            rec["status"] = "error"
            return self.reply_error(rec, 400, f"{rec['compat']}: {e}")
        rec["upstream_path"] = up_path.split("?")[0]
        u = cfg.search_up
        headers = {"Accept-Encoding": "identity", "X-Request-Id": rec["request_id"],
                   "User-Agent": self.headers.get("User-Agent") or "gaac-gateway-compat/1",
                   "Content-Length": str(len(up_body))}
        if ctype:
            headers["Content-Type"] = ctype
        if cfg.search_key:
            headers["Authorization"] = f"Bearer {cfg.search_key}"
        full = (u.path.rstrip("/") + up_path) if u.path else up_path
        up = {"method": method, "path": full, "headers": redact_headers(headers.items()), **body_field(up_body)}
        self._cap["upstream"] = up
        conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(
            u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=min(cfg.timeout, COMPAT_TIMEOUT))
        try:
            conn.request(method, full, body=up_body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            up_headers = resp.getheaders()
        except Exception as e:
            conn.close()
            rec["status"], rec["error"] = "error", f"{type(e).__name__}: {e}"[:300]
            self.send_json(502, {"error": {"message": "gateway upstream error", "type": "gateway"}})
            rec.update(http_status=502)
            rec["e2e_s"] = round(time.monotonic() - t0, 6)
            self.log.write(rec)
            self.write_capture(rec)
            return
        conn.close()
        up.update({"status": resp.status, "response_headers": redact_headers(up_headers),
                   "response": body_field(data)})
        rec["upstream_http_status"] = resp.status
        rec["upstream_request_id"] = resp.getheader("x-request-id")
        exit_code = resp.getheader("X-GAAC-Exit-Code")
        if exit_code is not None:
            rec["exit_code"] = exit_code
        if not 200 <= resp.status < 300:  # 上游拒绝（401、429、5xx 等）：状态码与回复原样交给 Agent
            code, out = resp.status, data
            out_ctype = resp.getheader("Content-Type") or "application/json"
        else:
            try:
                if sub == "/v1/search":
                    code, obj = 200, compat_search_response(req.get("query") or req.get("q"), n, data)
                else:
                    code, obj = compat_read_response(url, max_chars, resp.getheader("Content-Type"), data, exit_code)
            except ValueError:
                code, obj = 502, {"error": {"message": "upstream reply is not valid JSON", "type": "gateway"}}
            out, out_ctype = json.dumps(obj, ensure_ascii=False).encode(), "application/json"
        rec["http_status"] = code
        rec["status"] = "ok" if 200 <= code < 300 else "error"
        if rec["status"] == "error" and code != resp.status:
            rec["error"] = f"{rec['compat']} adapter: HTTP {code}"
        reply_headers = [("Content-Type", out_ctype), ("Content-Length", str(len(out))),
                         ("X-GAAC-Compat", f"{rec['compat']} -> {method} {rec['upstream_path']}")]
        for k, v in up_headers:
            if k.lower() in ("x-gaac-upstream", "x-request-id", "retry-after", "x-gaac-exit-code"):
                reply_headers.append((k, v))
            elif k.lower() == "x-gaac-trace":
                reply_headers.append(("X-GAAC-Upstream-Trace", v))
        self._cap["resp_status"], self._cap["resp_headers"], self._cap["resp_body"] = code, reply_headers, [out]
        if cfg.bodies:
            with open(os.path.join(cfg.bodies, "search", rec["id"] + ".json"), "w", encoding="utf-8") as f:
                json.dump({"path": rec["path"], "status": code, "search_api": rec["search_api"],
                           "action": rec.get("action"), "compat": rec["compat"],
                           "request": body.decode("utf-8", "replace"), "response": out.decode("utf-8", "replace"),
                           "upstream_path": rec["upstream_path"], "upstream_status": resp.status,
                           "upstream_response": data.decode("utf-8", "replace")}, f, ensure_ascii=False)
        try:
            self.send_response(code)
            for k, v in reply_headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(out)
        except (BrokenPipeError, ConnectionResetError):
            rec["status"] = "client_disconnected"
        rec["e2e_s"] = round(time.monotonic() - t0, 6)
        self.log.write(rec)
        self.write_capture(rec)

    def send_json(self, code, obj):
        msg = json.dumps(obj).encode()
        if getattr(self, "_cap", None) is not None:
            self._cap["reply"] = msg  # 计量网关自己回的错误也录下来，Agent 看到什么就录什么
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
        except Exception:
            pass

    def reply_error(self, rec, code, message):
        self.send_json(code, {"error": {"message": message, "type": "gateway"}})
        rec.update(http_status=code, e2e_s=0.0, error=message)
        self.log.write(rec)
        self.write_capture(rec)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", default="0.0.0.0:18000")
    ap.add_argument("--upstream", required=True, help="推理服务根地址，如 http://10.25.1.2:30000")
    ap.add_argument("--upstream-key", default=os.environ.get("GAAC_UPSTREAM_KEY"),
                    help="上游需要鉴权时填写（或环境变量 GAAC_UPSTREAM_KEY）；不填则透传 Agent 自带的 Authorization")
    ap.add_argument("--anthropic-upstream", default=None,
                    help="Anthropic Messages 协议的上游根地址（如 https://api.deepseek.com/anthropic）；不填则与 --upstream 相同")
    ap.add_argument("--anthropic-key", default=os.environ.get("GAAC_ANTHROPIC_KEY"),
                    help="Anthropic 上游 key（或环境变量 GAAC_ANTHROPIC_KEY）；不填则用 --upstream-key")
    ap.add_argument("--search-upstream", default=None, help="搜索网关根地址；不填则 /search 返回 404")
    ap.add_argument("--search-key", default=os.environ.get("GAAC_SEARCH_KEY"),
                    help="本队搜索 key（或环境变量 GAAC_SEARCH_KEY），由计量网关注入，选手不接触")
    ap.add_argument("--tool-upstream", action="append", default=[], metavar="NAME=URL",
                    help="外部 HTTP 数据或工具接口（可重复），Agent 经 /tool/<NAME>/ 访问；key 取环境变量 GAAC_TOOL_KEY_<NAME>")
    ap.add_argument("--capture", default=None,
                    help="全量录制目录：每个请求与回复原样按会话写入 <DIR>/<会话>.jsonl（赛务侧私有）")
    ap.add_argument("--team", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--bodies", default=None, help="另存请求体与回复的目录（轨迹审计用，赛务侧私有）")
    ap.add_argument("--timeout", type=float, default=1800)
    ap.add_argument("--takeover", action="append", default=[], metavar="HOST:PORT",
                    help="透明端口接管：另在标准推理端口监听（可重复），无前缀请求按对端进程归属到 trial")
    ap.add_argument("--session-registry", default=None,
                    help="运行器写的在途 trial 登记表（JSON），无前缀请求据此归属；接管端口必须配")
    ap.add_argument("--no-include-usage", dest="include_usage", action="store_false",
                    help="不给流式请求补 stream_options.include_usage（默认补，否则拿不到流式 usage）")
    a = ap.parse_args()
    a.up = urlsplit(a.upstream)
    a.search_up = urlsplit(a.search_upstream) if a.search_upstream else None
    a.anthropic_up = urlsplit(a.anthropic_upstream) if a.anthropic_upstream else None
    a.tool_ups, a.tool_keys = {}, {}
    for spec in a.tool_upstream:
        name, _, url = spec.partition("=")
        if not name or not url or "/" in name:
            raise SystemExit(f"--tool-upstream 写法应为 NAME=URL：{spec}")
        a.tool_ups[name] = urlsplit(url)
        key = os.environ.get("GAAC_TOOL_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper())
        if key:
            a.tool_keys[name] = key
    if a.bodies:
        for sub in ("bodies", "resp", "search"):
            os.makedirs(os.path.join(a.bodies, sub), exist_ok=True)
    Handler.cfg, Handler.log = a, Log(a.log)
    Handler.capture = Capture(a.capture) if a.capture else None
    if a.takeover and not a.session_registry:
        raise SystemExit("--takeover 需要 --session-registry")
    for spec in a.takeover:  # 接管端口与主端口同一套处理逻辑
        h, _, p = spec.rpartition(":")
        tsrv = ThreadingHTTPServer((h or "127.0.0.1", int(p)), Handler)
        tsrv.daemon_threads = True
        threading.Thread(target=tsrv.serve_forever, daemon=True).start()
    host, port = a.listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    print(f"[gaac-gateway] {a.listen} → {a.upstream}，搜索 → {a.search_upstream or '未配置'}，"
          f"工具 → {','.join(sorted(a.tool_ups)) or '未配置'}，队伍 {a.team}，日志 {a.log}，"
          f"全量录制 → {a.capture or '关闭'}" + (f"，透明接管 {','.join(a.takeover)}" if a.takeover else ""), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
