"""Plan, request, challenge, repair and publish a versioned BookBridge practice bank."""

import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from axplus.common import digest, load, save
from tools.bookbridge.target import interpreter

from .grade import normalize, score

PASS = 80
EXAMPLES = Path(__file__).parent / "examples"


def require(ok, why):
    if not ok:
        raise ValueError(why)


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bundled(revised=False):
    plan = load(EXAMPLES / "bookbridge-plan.json")
    response = load(EXAMPLES / "bookbridge-codex.json")
    if revised:
        update = load(EXAMPLES / "revision-2.json")
        plan["version"] = update["version"]
        response["origin"] += "。使用第二版练习评分规则"
        by_id = {item["id"]: item for item in response["items"]}
        for key, changes in update["changes"].items():
            rules = {c["id"]: c for c in by_id[key]["criteria"]}
            for name, patch in changes.items():
                rules[name].update(patch)
    return plan, response


def validate_plan(plan):
    require(
        isinstance(plan, dict)
        and set(plan) == {"goals", "version"}
        and isinstance(plan["version"], str)
        and plan["version"].strip(),
        "计划须包含 version 和 goals",
    )
    goals = plan["goals"]
    require(isinstance(goals, list) and goals, "出题目标不能为空")
    seen = set()
    for g in goals:
        require(
            isinstance(g, dict) and set(g) == {"id", "focus", "chunks", "target", "style"},
            "出题目标字段错误",
        )
        name = g["id"]
        require(
            isinstance(name, str) and re.fullmatch("[a-z0-9][a-z0-9-]{0,63}", name) and name not in seen,
            "目标 ID 非法或重复",
        )
        seen.add(name)
        require(
            g["target"] in ("en", "ja")
            and g["style"] in ("literary", "plain", "faithful")
            and type(g["chunks"]) is int
            and g["chunks"] > 0
            and isinstance(g["focus"], str)
            and g["focus"].strip(),
            "目标的语言、风格、分块或考点不合法",
        )


def validate_rules(rows):
    require(isinstance(rows, list) and 2 <= len(rows) <= 20, "评分项需为 2 至 20 项")
    keys = set()
    for c in rows:
        require(
            isinstance(c, dict)
            and set(c) <= {"id", "label", "weight", "required", "all", "sequence", "times", "exclude"},
            "评分项含未知字段",
        )
        require(re.fullmatch("[a-z0-9_-]+", c["id"]) and c["id"] not in keys, "评分项 ID 重复或非法")
        keys.add(c["id"])
        require(
            c["label"].strip() and type(c["weight"]) is int and c["weight"] > 0, "缺少说明或权重无效"
        )
        require(type(c.get("required", False)) is bool, "必过项需为布尔值")
        require(("all" in c) != ("sequence" in c), "须指定命中组或顺序组")
        require(
            type(c.get("times", 1)) is int
            and 1 <= c.get("times", 1) <= 20
            and not ("sequence" in c and "times" in c),
            "重复次数无效",
        )
        groups = c.get("all", c.get("sequence"))
        require(isinstance(groups, list) and 1 <= len(groups) <= 20, "缺少匹配组")
        for words in groups + ([c["exclude"]] if "exclude" in c else []):
            require(
                isinstance(words, list)
                and 1 <= len(words) <= 30
                and all(isinstance(w, str) and w.strip() and len(w) <= 120 for w in words),
                "只允许非空字面短语",
            )
    require(
        sum(c["weight"] for c in rows) == 100 and any(c.get("required") for c in rows),
        "权重合计需为 100，且有必过项",
    )


def mutation(text, pair):
    require(
        isinstance(pair, list)
        and len(pair) == 2
        and all(isinstance(v, str) and v.strip() for v in pair),
        "缺少变体",
    )
    before, after = pair
    require(before in text and normalize(before) != normalize(after), "变体没有改变译文")
    return text.replace(before, after)


def evaluate(goal, draft, version):
    require(
        set(draft)
        == {
            "id",
            "title",
            "summary",
            "text",
            "glossary",
            "translation",
            "review",
            "criteria",
            "negative",
            "variant",
        },
        "请按单题示例返回全部且仅有的字段",
    )
    require(draft["id"] == goal["id"], "目标 ID 错误")
    require(
        draft["title"].strip() and draft["summary"].strip() and draft["review"].strip(),
        "题目缺少标题、总结或复核要点",
    )
    payload = {
        "title": draft["title"],
        "text": draft["text"],
        "target": goal["target"],
        "style": goal["style"],
        "glossary": draft["glossary"],
        "chunk_chars": 500,
    }
    require(
        len(payload["title"]) <= 120
        and len(payload["text"]) <= 1_000_000
        and "\x00" not in payload["text"]
        and re.search("[一-鿿]", payload["text"]),
        "需要有效中文原文和标题",
    )
    require(
        isinstance(payload["glossary"], dict)
        and len(payload["glossary"]) <= 100
        and all(
            isinstance(t, str) and t.strip() and k.strip() and len(k) <= 80 and len(t) <= 120
            for k, t in payload["glossary"].items()
        ),
        "无效术语表",
    )
    task = {
        "schema": "gaac-task/1",
        "task_id": "deep-research-" + goal["id"],
        "track": "deep-research",
        "task_set": "practice",
        "version": version,
        "needs_search": False,
        "time_limit_s": 120,
        "inputs": [],
        "prompt": json.dumps(payload, ensure_ascii=False),
        "deliverables": [{"path": "translation.md", "kind": "md", "min_bytes": 1}],
    }
    validate_rules(draft["criteria"])
    rubric = {"pass_score": PASS, "criteria": draft["criteria"], "manual": draft["review"]}
    reference = draft["translation"]
    for source, term in payload["glossary"].items():
        require(source in payload["text"] and term in reference, "原文或译文缺术语")
    good = score(payload, rubric, reference)
    alt = score(payload, rubric, mutation(reference, draft["variant"]))
    negative = draft["negative"]
    bad = score(payload, rubric, mutation(reference, negative["swap"]))
    require(good["quality_pass"] and good["quality_score"] == 100, "参考答案未满分")
    require(alt["quality_pass"], "等价表达被拒绝")
    require(
        not bad["quality_pass"]
        and any(
            c["id"] == negative["id"] and not c["passed"] and c["required"] for c in bad["criteria"]
        ),
        "反例未触发指定必过项",
    )
    checks = {
        "reference": good,
        "alternative": alt,
        "negative": bad,
        "variant": draft["variant"],
        "fault": negative,
    }
    return task, rubric, checks


def check_bookbridge(bb, task, chunks):
    if bb is None:
        from .participant import chapters

        require(
            len(chapters(json.loads(load(task)["prompt"]))) == chunks, "便携模式下实际分块数不符合目标"
        )
        return
    # Run the real task parser and chapter splitter in the target's own environment.
    code = """import json,sys
from pathlib import Path
from bookbridge.gaac_task import load_task
from bookbridge.chunking import split_text
job,_,_,_=load_task(Path(sys.argv[1]))
print(len(split_text(job.text,job.chunk_chars)))"""
    result = subprocess.run(
        [interpreter(bb, require_entry=False), "-B", "-c", code, task.resolve()],
        cwd=bb,
        env={k: v for k, v in os.environ.items() if not k.startswith("GAAC_AUTHOR_")},
        check=False,
        capture_output=True,
        text=True,
        timeout=25,
    )
    if result.returncode:
        raise ValueError("BookBridge 解析失败 " + result.stderr[-350:])
    require(int(result.stdout) == chunks, "实际分块数不符合目标")


def rubric_md(rules):
    lines = [
        "# 译文评分表",
        "",
        "本题满分 100 分。练习门槛为 80 分，须通过所有必过项及译稿格式与目标语初筛。",
        "每项全部命中得满分，否则得零分。各组以“且”相连，组内以“或”相连。忽略大小写并统一空白和全角字符。",
        "",
    ]
    for c in rules["criteria"]:
        title = c["label"] + " · " + str(c["weight"]) + " 分" + (" · 必过" if c.get("required") else "")
        groups = c.get("all", c.get("sequence"))
        expr = " 且 ".join("（" + " 或 ".join(words) + "）" for words in groups)
        if "sequence" in c:
            expr += "。每组只出现一次，按上述顺序出现"
        if "times" in c:
            expr += f"。每组至少出现 {c['times']} 次"
        if "exclude" in c:
            expr += "。不得出现 " + "、".join(c["exclude"])
        lines.extend(["## " + title, "", expr, ""])
    return "\n".join(lines + ["## 人工复核", "", rules["manual"], ""])


def request(goal, error, avoid):
    return {
        "goal": goal,
        "avoid_titles": avoid,
        "repair": error,
        "instruction": "按目标原创一段中文，给出完整参考译文、中文总结和逐题评分表。按 BookBridge 每块 500 字，章节另起一块。权重合计 100，提供必过项及其错误变体和可接受变体。只返回同示例结构的单题 JSON。禁止命令和正则表达式。",
        "example": load(EXAMPLES / "bookbridge-codex.json")["items"][0],
    }


def saved_author(plan, session):
    require(
        isinstance(session, dict) and set(session) <= {"author", "model", "origin", "date", "items"},
        "答卷元数据字段无效",
    )
    require(
        all(isinstance(session.get(k), str) and session[k].strip() for k in ("author", "model")),
        "答卷需要 author 和 model",
    )
    require(
        all(isinstance(session[k], str) for k in ("origin", "date") if k in session),
        "答卷 origin 和 date 应为文本",
    )
    rows = session.get("items")
    require(
        isinstance(rows, list)
        and all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows),
        "items 必须是带 id 的题目数组",
    )
    by_id = {r["id"]: r for r in rows}
    require(
        len(rows) == len(by_id) and set(by_id) == {g["id"] for g in plan["goals"]},
        "目标与答卷 ID 不匹配或重复",
    )

    def provider(message):
        key = message["goal"]["id"]
        if message["repair"]:
            raise ValueError("请修订答卷 " + key + " " + message["repair"])
        return by_id[key]

    return {k: v for k, v in session.items() if k != "items"}, provider


def build(plan, provider, origin, dest, bb):
    validate_plan(plan)
    goals = plan["goals"]
    require(not dest.exists(), "已存在的题库不可覆盖，请使用新目录")
    index = {
        "version": plan["version"],
        "profile": "bookbridge-practice",
        "origin": origin,
        "plan_hash": digest(plan),
        "items": [],
    }
    if bb is None:
        index["validator"] = "portable-chapters/1"
    seen = set()
    events = []
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "bank"
        for goal in goals:
            key = goal["id"]
            folder = stage / key
            error = None
            for attempt in range(1, 4):
                events.append({"id": key, "action": "repair" if error else "author", "attempt": attempt})
                try:
                    draft = provider(request(goal, error, [r["title"] for r in index["items"]]))
                except json.JSONDecodeError:
                    error = "回答必须是可解析的单题 JSON 对象"
                    events.append({"id": key, "action": "reject", "reason": error})
                    if attempt == 3:
                        raise ValueError(error) from None
                    continue
                try:
                    draft = {
                        **draft,
                        "summary": draft["summary"].strip(),
                        "translation": draft["translation"].strip(),
                    }
                    public, rules, checks = evaluate(goal, draft, plan["version"])
                    source = normalize(draft["text"])
                    require(source not in seen, "原文重复")
                    save(folder / "task.json", public)
                    check_bookbridge(bb, folder / "task.json", goal["chunks"])
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    error = str(exc)
                    events.append({"id": key, "action": "reject", "reason": error})
                    if attempt == 3:
                        raise ValueError(f"{key} 修正后仍未通过，停止入库：{error}") from exc
                    continue
                seen.add(source)
                break
            save(folder / "rubric.json", rules)
            save(folder / "validation.json", checks)
            (folder / "translation.md").write_text(draft["translation"].strip() + "\n", encoding="utf-8")
            (folder / "summary.md").write_text(draft["summary"].strip() + "\n", encoding="utf-8")
            (folder / "rubric.md").write_text(rubric_md(rules), encoding="utf-8")
            index["items"].append(
                dict(
                    **goal,
                    title=draft["title"],
                    task_id=public["task_id"],
                    task_hash=digest(public),
                    rubric_hash=digest(rules),
                    author_hash=digest(draft),
                    files={p.name: fingerprint(p) for p in sorted(folder.iterdir())},
                )
            )
            events.append(
                {
                    "id": key,
                    "action": "verified",
                    "checks": [
                        "portable" if bb is None else "load_task",
                        "chunks",
                        "reference",
                        "variant",
                        "negative",
                    ],
                }
            )
        save(stage / "events.json", events)
        index["events_hash"] = digest(events)
        save(stage / "index.json", index)
        verify(stage)
        stage.rename(dest)
    return index


def verify(root):
    data = load(root / "index.json")
    require(digest(load(root / "events.json")) == data["events_hash"], "事件记录有变化")
    goals = [{k: row[k] for k in ("id", "focus", "chunks", "target", "style")} for row in data["items"]]
    plan = {"version": data["version"], "goals": goals}
    validate_plan(plan)
    require(digest(plan) == data["plan_hash"], "出题计划与题库索引不一致")
    require(
        [ev["id"] for ev in load(root / "events.json") if ev["action"] == "verified"]
        == [g["id"] for g in goals],
        "事件缺少题目",
    )
    seen = set()
    for e in data["items"]:
        key = e["id"]
        require(key not in seen and re.fullmatch("[a-z0-9-]+", key), "非法或重复 ID")
        seen.add(key)
        folder = root / key
        require(
            not folder.is_symlink()
            and set(e["files"])
            == {
                "task.json",
                "rubric.json",
                "rubric.md",
                "translation.md",
                "summary.md",
                "validation.json",
            },
            "题目证据清单不完整",
        )
        for name, sha in e["files"].items():
            require(
                not (folder / name).is_symlink()
                and Path(name).name == name
                and fingerprint(folder / name) == sha,
                f"{key} 内容有变化 {name}",
            )
        task = load(folder / "task.json")
        rules = load(folder / "rubric.json")
        require(
            task["task_id"] == e["task_id"]
            and digest(task) == e["task_hash"]
            and digest(rules) == e["rubric_hash"],
            "索引不一致",
        )
        checks = load(folder / "validation.json")
        payload = json.loads(task["prompt"])
        draft = {
            "id": key,
            "title": e["title"],
            "text": payload["text"],
            "glossary": payload["glossary"],
            "translation": (folder / "translation.md").read_text().strip(),
            "summary": (folder / "summary.md").read_text().strip(),
            "review": rules["manual"],
            "criteria": rules["criteria"],
            "variant": checks["variant"],
            "negative": checks["fault"],
        }
        require(
            digest(draft) == e["author_hash"]
            and evaluate(e, draft, data["version"]) == (task, rules, checks),
            "答案或校验结果无法复算",
        )
    require(bool(seen), "空题库")
    return data


def configure(root, bb, upstream, model, count, seed, tokenizer=None):
    from tools.bookbridge.quickstart import settings

    root = root.resolve()
    idx = verify(root)
    rows = idx["items"]
    if count is not None:
        require(1 <= count <= len(rows), "抽样数量超出范围")
        rows = random.Random(seed).sample(rows, count)
    cfg = settings(bb, upstream, model, tokenizer, task_override=root / rows[0]["id"] / "task.json")
    if bb is not None and idx.get("validator") == "portable-chapters/1":
        for entry in rows:
            check_bookbridge(bb.resolve(), root / entry["id"] / "task.json", entry["chunks"])
    cfg.update(
        target_label="内置翻译客户端" if bb is None else "BookBridge",
        bank_digest=digest(idx),
        tasks=[str(root / e["id"] / "task.json") for e in rows],
        graders={
            "deep-research": [sys.executable, "-B", "-m", "taskforge.grade", str(root), digest(idx)]
        },
    )
    return cfg
