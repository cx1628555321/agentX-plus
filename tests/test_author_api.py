"""Offline protocol fixtures. Replace the HTTP transport before invoking any API code."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from axplus.common import load
from taskforge.__main__ import arguments, generate, main
from taskforge.agent import EXAMPLES
from taskforge.api import DirectAPI, ENDPOINTS, NoRedirect


def envelopes(text):
    return {
        "openai": {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
        },
        "openai-chat": {"choices": [{"finish_reason": "stop", "message": {"content": text}}]},
        "anthropic": {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]},
        "gemini": {
            "candidates": [{
                "finishReason": "STOP",
                "content": {"parts": [{"thought": True, "text": "omit"}, {"text": text}]},
            }]
        },
    }


def reply(obj):
    return io.BytesIO(json.dumps(obj).encode())


class AuthorAPI(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"GAAC_UPSTREAM_KEY": "test-only"}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        mock = patch("taskforge.api.urllib.request.build_opener")
        self.http = mock.start().return_value.open
        self.addCleanup(mock.stop)

    def test_protocol_shapes_and_secret_selection(self):
        for protocol, route, header in [
            ("openai", "/responses", "authorization"),
            ("openai-chat", "/chat/completions", "authorization"),
            ("anthropic", "/messages", "x-api-key"),
            ("gemini", "/models/mock:generateContent", "x-goog-api-key"),
        ]:
            with self.subTest(protocol=protocol):
                base, key = ENDPOINTS[protocol]
                os.environ[key] = "sentinel"
                api = DirectAPI(protocol, "mock", timeout=12)
                self.http.return_value = reply(envelopes('{"id":"ok"}')[protocol])
                self.assertEqual(api.run({"goal": "hello"}), {"id": "ok"})
                request = self.http.call_args.args[0]
                self.assertEqual(self.http.call_args.kwargs["timeout"], 12)
                self.assertEqual(request.full_url, base + route)
                headers = {k.lower(): v for k, v in request.header_items()}
                self.assertEqual(headers[header], "Bearer sentinel" if header == "authorization" else "sentinel")
                self.assertNotIn(b"sentinel", request.data)
                self.assertIn(b"hello", request.data)
                self.assertNotIn("test-only", str(headers))

    def test_no_fallback_or_key_forwarding(self):
        with self.assertRaises(ValueError):
            DirectAPI("openai", "mock")
        os.environ["GAAC_AUTHOR_OPENAI_KEY"] = "official"
        with self.assertRaises(ValueError):
            DirectAPI("openai", None)
        with self.assertRaises(ValueError):
            DirectAPI("openai-chat", "mock", base="https://example.invalid/v1")
        os.environ["GAAC_AUTHOR_COMPAT_KEY"] = "local"
        for base in ("http://example.invalid", "https://key@example.invalid", "https://example.invalid/?key=x"):
            with self.assertRaises(ValueError):
                DirectAPI("openai-chat", "mock", base=base)
        self.http.assert_not_called()
        api = DirectAPI("openai-chat", "mock", base="http://127.0.0.1:9000/v1")
        self.http.return_value = reply(envelopes("{}")["openai-chat"])
        api.run({})
        req = self.http.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer local")
        self.assertEqual(json.loads(req.data)["max_tokens"], 4096)
        self.assertIsNone(NoRedirect().redirect_request(req, None, 307, "", {}, "https://example.invalid"))

    def test_http_error_and_truncation_stop_without_retries(self):
        os.environ["GAAC_AUTHOR_ANTHROPIC_KEY"] = "sentinel"
        api = DirectAPI("anthropic", "mock")
        self.http.side_effect = urllib.error.HTTPError("url", 403, "sentinel", {}, io.BytesIO(b"secret"))
        with self.assertRaisesRegex(ValueError, "403") as exc:
            api.run({})
        self.assertNotIn("sentinel", str(exc.exception))
        self.assertNotIn("secret", str(exc.exception))
        self.http.assert_called_once()
        self.http.side_effect = None
        self.http.return_value = reply(dict(envelopes("{}")["anthropic"], stop_reason="max_tokens"))
        with self.assertRaises(ValueError):
            api.run({})
        self.assertEqual(self.http.call_count, 2)

    def test_build_and_call_budget(self):
        os.environ["GAAC_AUTHOR_OPENAI_KEY"] = "sentinel"
        item = load(EXAMPLES / "one-response.json")["items"][0]
        with tempfile.TemporaryDirectory() as temp:
            bank = Path(temp) / "bank"
            args = arguments().parse_args([
                "build", "--portable", "--api", "openai", "--agent-model", "mock",
                "--bank", str(bank), "--plan", str(EXAMPLES / "one-plan.json"), "--max-calls", "1",
            ])
            self.http.return_value = reply(envelopes("invalid")["openai"])
            with self.assertRaisesRegex(ValueError, "上限"):
                generate(args)
            self.http.assert_called_once()
            self.assertFalse(bank.exists())
            self.http.return_value = reply(envelopes(json.dumps(item))["openai"])
            index = generate(args)
            self.assertEqual(index["origin"]["calls"], 1)
            self.assertEqual(index["origin"]["origin"], "direct API")
            self.assertNotIn("sentinel", json.dumps(index))

    def test_review_and_source_exclusivity(self):
        for args in (["build", "--author", "codex"], ["review", "--judge", "claude", "--run", "x", "--out", "y"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                arguments().parse_args([*args, "--api", "gemini"])
        os.environ["GAAC_AUTHOR_GEMINI_KEY"] = "sentinel"
        opinion = {"reviewer": "mock", "items": []}
        self.http.return_value = reply(envelopes(json.dumps(opinion))["gemini"])
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "opinion.json"
            argv = ["taskforge", "review", "--run", temp, "--out", str(out), "--api", "gemini", "--agent-model", "mock"]
            with (
                patch.object(sys, "argv", argv),
                patch("taskforge.__main__.audit", return_value={}),
                patch("taskforge.__main__.packet", return_value={"instruction": "review"}),
                patch("taskforge.__main__.attach") as attach,
                patch("taskforge.__main__.os.umask"),
                redirect_stdout(io.StringIO()),
            ):
                main()
            attach.assert_called_once()
            self.http.assert_called_once()
            self.assertEqual(load(out)["driver"], "api/gemini")
