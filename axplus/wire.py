"""Client-side stream metering and transparent loopback boundary for AgentX."""

import contextlib
import http.client
import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .common import append, digest, gateway, rows
from .metrics import inference


class Stream:
    def __init__(self):
        self.parts = []
        self.text = []
        self.finish = None
        self.done = False
        self.usage = {}
        self.cursor = 0
        self.bad = False

    def feed(self, line, ms):
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if not data:
            return
        if self.done:
            self.bad = True
        if data == b"[DONE]":
            self.done = True
            return
        obj = json.loads(data)
        if obj.get("error"):
            self.bad = True
        self.usage.update(obj.get("usage") or {})
        choices = obj.get("choices") or []
        if len(choices) > 1:
            self.bad = True
        for ch in choices:
            if ch.get("finish_reason"):
                self.finish = ch["finish_reason"]
            d = ch.get("delta") or {}
            if d.get("content"):
                self.text.append(d["content"])
            args = [(t.get("function") or {}).get("arguments") for t in d.get("tool_calls") or []]
            count, _ = gateway._chunk_output_tokens_from_event(obj)
            cum = gateway._event_cum_output_tokens(obj)
            if not any([d.get("content"), d.get("reasoning_content"), d.get("reasoning"), *args]):
                continue
            prev = self.cursor
            self.cursor = (
                cum if cum is not None else (prev + count if count and prev is not None else None)
            )
            if cum and prev is not None and (cum <= prev or (count and cum != prev + count)):
                self.bad = True
            self.parts.append((ms, self.cursor))

    def summary(self):
        a, b = (
            (self.parts[0], self.parts[-1])
            if self.parts
            else ((None, None), (None, None))
        )
        total = self.usage.get("completion_tokens")
        if b[1] is not None and total is not None and b[1] > total:
            self.bad = True
        return dict(
            status="ok"
            if self.parts and self.finish and self.done and not self.bad
            else "invalid",
            done=self.done,
            finish=self.finish,
            chunks=len(self.parts),
            ttft_ms=a[0],
            last_ms=b[0],
            first_tokens=a[1],
            last_tokens=b[1],
            cached=(self.usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
            input_tokens=self.usage.get("prompt_tokens"),
            output_tokens=total,
            text="".join(self.text),
        )


class Meter:
    def __init__(self, folder, config):
        self.folder = folder
        self.config = config
        folder.mkdir(parents=True, exist_ok=False)

    def send(self, body, key, role="fg", relay=None):
        """One accounting row per dispatch, including refused connections and truncated streams."""
        if body.get("stream") is not True or body.get("n", 1) != 1:
            raise ValueError("需要 n=1 流式 chat 请求")
        if self.config.get("adaptive") and any(
            (p / "THERMAL_STOP").exists()
            for p in [self.folder, *list(self.folder.parents)[:2]]
        ):
            raise RuntimeError("温度保护已阻止新请求")
        url = urlsplit(self.config["upstream"])
        typ = {
            "http": http.client.HTTPConnection,
            "https": http.client.HTTPSConnection,
        }[url.scheme]
        conn = typ(url.hostname, url.port, timeout=self.config.get("timeout_s", 60))
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if os.getenv("GAAC_UPSTREAM_KEY"):
            headers["Authorization"] = "Bearer " + os.environ["GAAC_UPSTREAM_KEY"]
        payload = json.dumps(body, ensure_ascii=False).encode()
        entry = dict(id=uuid.uuid4().hex, key=key, role=role, hash=digest(body))
        if body.get("ignore_eos") and (
            "max_tokens" in body or "max_completion_tokens" in body
        ):
            entry["fixed_output"] = body.get(
                "max_completion_tokens", body.get("max_tokens")
            )
        append(self.folder / "sent.jsonl", entry)
        stream = Stream()
        started = False
        entry["send"] = time.monotonic()
        try:
            conn.request(
                "POST", url.path.rstrip("/") + "/v1/chat/completions", payload, headers
            )
            resp = conn.getresponse()
            entry["http"] = resp.status
            if relay:
                relay.send_response(resp.status)
                relay.send_header(
                    "Content-Type", resp.getheader("Content-Type", "text/event-stream")
                )
                relay.end_headers()
                started = True
            for line in resp:
                ms = (time.monotonic() - entry["send"]) * 1000
                if resp.status == 200:
                    stream.feed(line, ms)
                if relay:
                    relay.wfile.write(line)
                    relay.wfile.flush()
            entry.update(stream.summary())
            if resp.status != 200:
                entry["status"] = "http_error"
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            http.client.HTTPException,
        ) as exc:
            entry.update(status="error", error=type(exc).__name__)
            if relay and not started:
                relay.send_error(502)
        finally:
            conn.close()
            entry["end"] = time.monotonic()
            entry["e2e_ms"] = (entry["end"] - entry["send"]) * 1000
            append(
                self.folder / "terminal.jsonl",
                {k: v for k, v in entry.items() if k != "text"},
            )
        return entry

    def records(self):
        sent, term = [rows(self.folder / f"{name}.jsonl") for name in ("sent", "terminal")]
        idx = {r["id"]: r for r in term}
        if (
            len(idx) != len(sent)
            or len(idx) != len(term)
            or len({r["id"] for r in sent}) != len(sent)
            or any(not s.items() <= idx.get(s["id"], {}).items() for s in sent)
        ):
            raise ValueError("请求台账缺失或被替换")
        return [idx[x["id"]] for x in sent]

    def report(self):
        data = self.records()
        return inference([x["id"] for x in data], data, self.config.get("slo"))


@contextlib.contextmanager
def serve(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@contextlib.contextmanager
def boundary(meter):
    class Relay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path != "/v1/models":
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": meter.config["model"]}]}).encode())

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                return self.send_error(404)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            meter.send(body, self.headers.get("X-Request-Id", uuid.uuid4().hex), relay=self)

    with serve(Relay) as url:
        yield url
