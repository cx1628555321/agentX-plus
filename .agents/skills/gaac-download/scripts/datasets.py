"""The only network path is the explicit --fetch branch."""

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "references/sources.json"


def verify(path, item):
    if path.stat().st_size != item["size"]:
        raise ValueError("size mismatch")
    with path.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    if sha != item["sha256"]:
        raise ValueError("sha256 mismatch")


def fetch(path, item):
    if path.exists():
        return verify(path, item)
    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free < item["size"]:
        raise OSError("insufficient space")
    if not item["url"].startswith("https://"):
        raise ValueError("HTTPS required")
    with tempfile.TemporaryDirectory(dir=path.parent) as d:
        tmp = Path(d) / "asset"
        with urllib.request.urlopen(item["url"], timeout=90) as r, tmp.open("xb") as out:
            if not r.geturl().startswith("https://"):
                raise ValueError("redirect to non-HTTPS")
            while chunk := r.read(1024**2):
                if out.tell() + len(chunk) > item["size"]:
                    raise ValueError("oversize")
                out.write(chunk)
        verify(tmp, item)
        os.link(tmp, path)


def main():
    data = json.loads(SOURCE.read_text())
    p = argparse.ArgumentParser()
    p.add_argument("id", nargs="?", choices=sorted(data))
    p.add_argument("--dest", type=Path, default=SOURCE.parents[4] / "datasets")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--fetch", action="store_true")
    g.add_argument("--verify", action="store_true")
    a = p.parse_args()
    if (a.fetch or a.verify) and not a.id:
        p.error("请指定单个 ID")
    for key in [a.id] if a.id else data:
        item = data[key]
        path = a.dest / (key + ".jsonl")
        print(json.dumps(dict(id=key, path=str(path), **item), ensure_ascii=False))
        if a.fetch:
            fetch(path, item)
        if a.verify or a.fetch:
            verify(path, item)
            print("verified", key)


if __name__ == "__main__":
    main()
