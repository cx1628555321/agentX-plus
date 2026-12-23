"""Explicit, non-streaming model API transports for authors and reviewers."""

import http.client
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit

from .agent import require
from .drivers import model_prompt, parse_object

ENDPOINTS = {
    "openai": ("https://api.openai.com/v1", "GAAC_AUTHOR_OPENAI_KEY"),
    "openai-chat": ("https://api.openai.com/v1", "GAAC_AUTHOR_OPENAI_KEY"),
    "anthropic": ("https://api.anthropic.com/v1", "GAAC_AUTHOR_ANTHROPIC_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta", "GAAC_AUTHOR_GEMINI_KEY"),
}
MAX_RESPONSE = 8 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Authentication headers must never be forwarded to a second endpoint.
        return None


def compatible_base(value):
    url = urlsplit(value)
    require(
        url.hostname
        and url.username is None
        and url.password is None
        and not url.query
        and not url.fragment
        and not re.search(r"[\s\\\x00-\x1f]", value)
        and (
            url.scheme == "https"
            or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
        ),
        "--api-base 需要 HTTPS 服务地址或本机 HTTP 地址，禁止凭据和查询参数",
    )
    if url.port is not None:
        require(url.port > 0, "端口无效")
    return value.rstrip("/")


def response_text(protocol, data):
    try:
        if protocol == "openai":
            require(data["status"] == "completed" and not data.get("error"), "OpenAI 响应未完成")
            parts = [
                p for message in data["output"] if message["type"] == "message"
                for p in message["content"]
            ]
            require(all(p["type"] == "output_text" for p in parts), "需要完整文本响应")
            text = "".join(p["text"] for p in parts)
        elif protocol == "openai-chat":
            choice = data["choices"][0]
            require(
                choice["finish_reason"] == "stop" and not choice["message"].get("refusal"),
                "Chat 响应未正常结束",
            )
            text = choice["message"]["content"]
        elif protocol == "anthropic":
            require(data["stop_reason"] == "end_turn", "Claude 响应未正常结束")
            text = "".join(p["text"] for p in data["content"] if p["type"] == "text")
        elif protocol == "gemini":
            reply = data["candidates"][0]
            require(reply["finishReason"] == "STOP", "Gemini 响应未正常结束")
            text = "".join(
                p["text"] for p in reply["content"]["parts"] if "text" in p and not p.get("thought")
            )
        else:
            raise ValueError("未知 API 协议")
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ValueError("API 响应结构不匹配，请核对协议和模型") from None
    require(isinstance(text, str) and text.strip(), "API 未返回有效文本")
    return text


class DirectAPI:
    """Use only the selected API's key. The caller counts requests, including repairs."""

    def __init__(self, protocol, model, timeout=180, max_tokens=4096, base=None):
        require(model and model.strip() and not model.startswith("-"), "--api 需要 --agent-model 模型 ID")
        require(timeout > 0 and max_tokens > 0, "超时和最大输出 token 数须为正")
        self.protocol = protocol
        self.model = model.strip()
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.base, key_env = ENDPOINTS[protocol]
        self.custom = base is not None
        if self.custom:
            require(protocol == "openai-chat", "--api-base 仅适用于 openai-chat")
            self.base = compatible_base(base)
            key_env = "GAAC_AUTHOR_COMPAT_KEY"
        if protocol == "gemini":
            require("/" not in self.model, "Gemini 请填写不带 models/ 前缀的模型 ID")
        self._key = os.environ.get(key_env, "")
        require(re.fullmatch(r"[!-~]+", self._key), f"请在本地启动环境中配置有效的 {key_env}")

    def _request(self, message):
        prompt = model_prompt(message)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        body = {"model": self.model}
        if self.protocol in ("openai", "openai-chat"):
            headers["Authorization"] = "Bearer " + self._key
        if self.protocol == "openai":
            route = "/responses"
            body.update(input=prompt, max_output_tokens=self.max_tokens, store=False)
        elif self.protocol == "openai-chat":
            route = "/chat/completions"
            body.update(messages=[{"role": "user", "content": prompt}], stream=False)
            body["max_tokens" if self.custom else "max_completion_tokens"] = self.max_tokens
        elif self.protocol == "anthropic":
            route = "/messages"
            headers.update({"x-api-key": self._key, "anthropic-version": "2023-06-01"})
            body.update(messages=[{"role": "user", "content": prompt}], max_tokens=self.max_tokens)
        else:
            route = "/models/" + quote(self.model, safe="") + ":generateContent"
            headers["x-goog-api-key"] = self._key
            body = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": self.max_tokens},
            }
        return urllib.request.Request(
            self.base + route, data=json.dumps(body, ensure_ascii=False).encode(), headers=headers
        )

    def run(self, message):
        request = self._request(message)
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=self.timeout) as reply:
                raw = reply.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ValueError(f"{self.protocol} HTTP {exc.code}，停止调用，未自动重试") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise ValueError(f"{self.protocol} 连接或读取失败，请核对服务和计费记录") from None
        require(len(raw) <= MAX_RESPONSE, "API 响应超过 8 MiB")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise ValueError("服务未返回有效 JSON，停止调用") from None
        # Only malformed model JSON may trigger the bounded question repair loop.
        return parse_object(response_text(self.protocol, data))
