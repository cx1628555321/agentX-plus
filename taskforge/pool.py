"""Separate practice and held-out material. Both remain in development mode."""

import json
import random
import re
import shutil
import tempfile
from pathlib import Path

from axplus.common import digest, load, save

from .agent import require, verify
from .grade import normalize


def partition(root, dest, count, seed):
    index = verify(root)
    require(not dest.exists(), "拆分需要新目录")
    require(0 < count < len(index["items"]), "练习和留出集合都不能为空")
    selected = set(random.Random(seed).sample([e["id"] for e in index["items"]], count))
    source_keys = set()
    events = load(root / "events.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "sets"
        for group in ("practice", "held-out"):
            rows = [e for e in index["items"] if (e["id"] in selected) == (group == "practice")]
            bank = stage / group
            for row in rows:
                src = root / row["id"]
                public = load(src / "task.json")
                key = re.sub(r"[\W_]+", "", normalize(json.loads(public["prompt"])["text"]))
                require(key not in source_keys, "存在仅标点或空白不同的重复原文，停止拆分")
                source_keys.add(key)
                folder = bank / row["id"]
                folder.mkdir(parents=True)
                for file in row["files"]:
                    shutil.copyfile(src / file, folder / file)
                if group == "practice":
                    save(stage / "public" / (row["id"] + ".json"), public)
            ids = {e["id"] for e in rows}
            subset = [ev for ev in events if ev["id"] in ids]
            goals = [{k: r[k] for k in ("id", "target", "style", "focus", "chunks")} for r in rows]
            subindex = {
                **index,
                "items": rows,
                "events_hash": digest(subset),
                "group": group,
                "seed": seed,
                "parent": digest(index),
                "plan_hash": digest({"version": index["version"], "goals": goals}),
            }
            save(bank / "events.json", subset)
            save(bank / "index.json", subindex)
            verify(bank)
        stage.rename(dest)
    return {"practice": count, "held-out": len(index["items"]) - count, "seed": seed}
