"""Shared local I/O. Never construct shell commands from task or model text."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor/gaac-data/runner"))

import gaac_eval_runner as gaac  # noqa: F401
import gaac_gateway as gateway  # noqa: F401

lock = threading.Lock()


def read(path):
    return Path(path).read_text(encoding="utf-8")


def load(path):
    return json.loads(read(path))


def rows(path):
    return [json.loads(line) for line in read(path).splitlines() if line.strip()]


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    os.replace(f.name, path)


def append(path, record):
    with lock, Path(path).open("a") as f:
        f.write(encode(record) + "\n")


def hook(config, name, payload):
    argv = config.get(name)
    if not isinstance(argv, list) or not argv or not all(isinstance(s, str) for s in argv):
        raise ValueError(f"需要配置受信任命令 {name}")
    result = subprocess.run(
        argv,
        input=encode(payload),
        capture_output=True,
        text=True,
        timeout=config.get("hook_timeout_s", 90),
        check=True,
    )
    obj = json.loads(result.stdout)
    if not isinstance(obj, dict):
        raise TypeError(f"{name} 需要返回 JSON 对象")
    return obj
