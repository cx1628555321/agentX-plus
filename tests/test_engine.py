"""Optional real AgentX entry point check, with a generated tokenizer and loopback-only origin."""

import os
import sys
import tempfile
import unittest
from importlib.metadata import version
from pathlib import Path

from test_workflow import Local

from axplus.common import rows, save
from axplus.replay import replay
from axplus.wire import serve


def tiny(folder):
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    tok = folder / "tiny"
    tok.mkdir()
    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "hello": 1, "one": 2, "two": 3}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer.save(str(tok / "tokenizer.json"))
    save(
        tok / "tokenizer_config.json",
        dict(
            tokenizer_class="PreTrainedTokenizerFast",
            unk_token="[UNK]",
            chat_template="{% for message in messages %}{{ message['content'] }} {% endfor %}",
        ),
    )
    save(tok / "config.json", dict(model_type="bert"))
    return tok


@unittest.skipUnless(os.getenv("AX_ENGINE_TEST") == "1", "optional real AgentX engine")
class Engine(unittest.TestCase):
    def test_real_cli(self):
        self.assertEqual(version("agentx-harness"), "1.0.14")
        with tempfile.TemporaryDirectory() as tmp, serve(Local) as url:
            folder = Path(tmp)
            tok = tiny(folder)
            cfg = dict(
                upstream=url,
                model="mock",
                tokenizer=str(tok),
                aiperf=str(Path(sys.executable).parent / "aiperf"),
                timeout_s=5,
                engine_timeout_s=100,
                slo=dict(ttft_ms=1000, e2e_ms=5000),
            )
            trace = [
                dict(
                    id=word,
                    body=dict(
                        model="mock",
                        messages=[dict(role="user", content=word)],
                        stream=True,
                        stream_options=dict(include_usage=True),
                        max_tokens=6,
                    ),
                )
                for word in ["one", "two"]
            ]
            try:
                result = replay(folder / "engine", cfg, [trace], 1, "agentx")
            except Exception:
                for path in (folder / "engine").rglob("*"):
                    if path.is_file() and path.name in (
                        "terminal.jsonl",
                        "aiperf.log",
                        "profile_export.jsonl",
                    ):
                        print(path.name, path.read_text()[-1800:])
                print((folder / "engine/engine.log").read_text()[-2500:])
                raise
            self.assertEqual(result["INF-1"]["value"], 100)
            self.assertEqual(len(rows(folder / "engine/terminal.jsonl")), 2)
