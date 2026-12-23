"""BookBridge practice grader. Only literal alternatives are accepted from authors."""

import json
import re
import sys
import unicodedata
from pathlib import Path

from axplus.common import digest, load


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).replace("’", "'").casefold().split())


def locate(text, words):
    # Latin words and Arabic numerals have boundaries. Japanese can run without spaces.
    options = []
    for word in sorted({normalize(s) for s in words}, key=len, reverse=True):
        a = r"(?<![a-z0-9])" if re.match("[a-z0-9]", word) else ""
        b = r"(?![a-z0-9])" if re.search("[a-z0-9]$", word) else ""
        options.append(a + re.escape(word) + b)
    return [m.start() for m in re.finditer("|".join(options), text)]


def score(payload, rules, text):
    clean = normalize(text)
    if payload["target"] == "ja":
        language = len(re.findall("[ぁ-ヿ]", clean)) >= 4
    else:
        language = len(re.findall("[a-z]", clean)) >= 20 and not re.search("[一-鿿]{4}", clean)
    native = bool(
        language
        and clean
        and clean != normalize(payload["text"])
        and not any(k in clean for k in ("<think>", "</think>", "\x00"))
    )
    details = []
    for spec in rules["criteria"]:
        sequence = "sequence" in spec
        groups = spec["sequence" if sequence else "all"]
        hits = [locate(clean, words) for words in groups]
        bad = [w for w in spec.get("exclude", []) if locate(clean, [w])]
        if sequence:
            passed = all(len(h) == 1 for h in hits) and hits == sorted(hits)
        else:
            passed = all(len(h) >= spec.get("times", 1) for h in hits)
        passed = passed and not bad
        details.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "weight": spec["weight"],
                "required": spec.get("required", False),
                "passed": passed,
                "points": spec["weight"] if passed else 0,
                "hits": [len(h) for h in hits],
                "conflicts": bad,
            }
        )
    points = sum(c["points"] for c in details)
    passed = (
        native
        and points >= rules["pass_score"]
        and all(c["passed"] or not c["required"] for c in details)
    )
    return {
        "quality_score": points,
        "quality_pass": passed,
        "native_pass": native,
        "criteria": details,
        "scorer": "bookbridge-literal-v1",
        "human_review": "待复核",
    }


def grade(root, item, index_hash):
    task = item["task"]
    index = load(root / "index.json")
    if digest(index) != index_hash:
        raise ValueError("题库索引与抽题时不一致")
    entry = next(e for e in index["items"] if e["task_id"] == task["task_id"])
    if digest(task) != entry["task_hash"]:
        raise ValueError("题目摘要不一致")
    rules = load(root / entry["id"] / "rubric.json")
    if digest(rules) != entry["rubric_hash"]:
        raise ValueError("评分表摘要不一致")
    out = Path(item["out"]) / "translation.md"
    if out.is_symlink() or not out.is_file():
        raise ValueError("缺少原生译稿")
    return score(json.loads(task["prompt"]), rules, out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    print(json.dumps(grade(Path(sys.argv[1]), json.load(sys.stdin), sys.argv[2]), ensure_ascii=False))
