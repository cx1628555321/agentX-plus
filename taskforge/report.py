"""Teacher-only HTML. Verify the original bank and evidence before showing any scores."""

import json
from copy import deepcopy
from html import escape

from axplus.common import digest, load, rows
from axplus.html_report import save_html

from .agent import fingerprint, mutation, require, verify
from .grade import score


def audit(root, run=None, notes=None):
    index = verify(root)
    trials = {}
    streams = []
    memory = {}
    if run:
        memory = load(run / "memory.json")
        observations = memory["observations"]
        if memory.get("bank"):
            require(memory["bank"] == digest(index), "运行时题库版本不一致")

        def checked(name):
            data = load(run / name / "result.json")
            require(digest(data) == observations[name]["sha256"], "运行结果摘要不符")
            return data

        result = checked("answer")
        if notes:
            require(digest(result) == notes["run_sha256"], "复核意见与本次运行不符")
        positions = {}
        for t in result["trials"]:
            rep = t["round"]
            task_id = t["task"]
            n = positions.setdefault(task_id, len(positions))
            group = trials.setdefault(task_id, [])
            require(type(rep) is int and rep == len(group), "试次轮号重复或不连续")
            group.append((t, run / "answer/evidence" / f"trial-{n:04d}-{rep}"))
        require(set(trials) <= {e["task_id"] for e in index["items"]}, "运行混入其他题目")
        for n, obs in observations.items():
            if not n.startswith(("agentx-", "timed-")) or obs["state"] not in ("complete", "partial"):
                continue
            metrics = checked(n)["metrics"]
            folder = run / n / "evidence"
            sent = rows(folder / "sent.jsonl")
            term = rows(folder / "terminal.jsonl")
            require(
                len(sent) == len(term) == len({s["id"] for s in sent}) == metrics["INF-1"]["n"]
                and {s["id"] for s in sent} == {t["id"] for t in term},
                "发送与终态不符",
            )
            streams.append({"tool": n, "requests": len(sent), "success": metrics["INF-1"]["success"]})
    else:
        require(not notes, "复核说明必须匹配一次运行")
    records = []
    for e in index["items"]:
        folder = root / e["id"]
        public = load(folder / "task.json")
        payload = json.loads(public["prompt"])
        rules = load(folder / "rubric.json")
        tests = load(folder / "validation.json")
        row = {
            "entry": e,
            "source": payload,
            "reference": (folder / "translation.md").read_text().strip(),
            "summary": (folder / "summary.md").read_text().strip(),
            "rubric": rules,
            "checks": tests,
        }
        if e["task_id"] not in trials:
            records.append(row)
            continue
        template = row
        for trial, d in trials[e["task_id"]]:
            row = dict(
                template,
                round=trial["round"] + 1,
                trial=trial["trial"],
                qualified=trial["qualified"],
                accepted=trial["accepted"],
                elapsed=round(trial["elapsed_s"], 2),
            )
            records.append(row)
            require(
                public == load(d / "task.json")
                and load(d / "public.json") == {k: v for k, v in public.items() if k != "inputs"},
                "题面不一致",
            )
            require(trial == load(d / "trial.json"), "试次内容不一致")
            work = d / "out/translation.md"
            evidence = load(d / "quality.json")
            require(evidence["outputs"] == trial["artifact_hashes"], "交付物清单不一致")
            artifacts = [f for f in trial["artifact_hashes"] if f["path"] == "translation.md"]
            if not artifacts:
                require(
                    not work.exists()
                    and not work.is_symlink()
                    and not trial["qualified"]
                    and trial["score"] is None,
                    "交付物与试次记录冲突",
                )
                row["failure"] = "未交付译稿，进程退出码 " + str(trial["process"]["exit_code"])
                continue
            require(
                len(artifacts) == 1
                and work.is_file()
                and not work.is_symlink()
                and fingerprint(work) == artifacts[0]["sha256"],
                "交付物摘要不一致",
            )
            if not evidence["grade"]:
                require(not trial["qualified"] and trial["score"] is None, "缺少判分证据")
                row["failure"] = "交付检查未通过，未判分"
                continue
            text = work.read_text(encoding="utf-8")
            grade = score(payload, rules, text)
            require(
                grade == evidence["grade"]
                and grade["quality_score"] == trial["score"]
                and grade["criteria"] == trial["criteria"],
                "无法复算原评分",
            )
            row.update(
                actual=text,
                points=trial["score"],
                qualified=trial["qualified"],
                accepted=trial["accepted"],
                elapsed=round(trial["elapsed_s"], 2),
                details=grade["criteria"],
                accounting=evidence["accounting"]["ok"],
                problems=evidence["accounting"].get("problems",[]),
                integrity=evidence["integrity"] and trial["verdict"]=="valid",
                requests=evidence["accounting"]["model_requests"],
                trial=trial["trial"],
            )
            if notes:
                row["note"] = notes["observations"][e["id"]]
                proposal = notes["proposal"]
                if e["id"] == proposal["task"]:
                    revised = deepcopy(rules)
                    criterion = next(c for c in revised["criteria"] if c["id"] == proposal["criterion"])
                    criterion["all"][proposal["group"]].extend(proposal["allow"])
                    review = score(payload, revised, text)
                    negative = score(payload, revised, mutation(text, proposal["counterexample"]))
                    require(
                        not negative["quality_pass"]
                        and not next(
                            c for c in negative["criteria"] if c["id"] == proposal["criterion"]
                        )["passed"],
                        "修正未挡住反例",
                    )
                    row["recheck"] = {
                        "points": review["quality_score"],
                        "passed": review["quality_pass"],
                        "negative_passed": negative["quality_pass"],
                        "proposal": proposal,
                    }
    return {
        "mode": memory.get("mode", "practice" if run else "catalog"),
        "target": memory.get("target") or ("BookBridge" if notes else "被测程序"),
        "model": memory.get("model") or "",
        "index": digest(index),
        "version": index["version"],
        "origin": index["origin"],
        "streams": streams,
        "records": records,
        "notes": notes,
    }


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f3f6fb;font:16px/1.65 -apple-system,'PingFang SC',sans-serif;color:#142949}
main,nav{max-width:1120px;margin:auto;padding:0 24px}header{background:white;border-bottom:1px solid #d9e2f0}
nav,.stats,.heading{display:flex;gap:14px;align-items:center;justify-content:space-between}
nav{min-height:60px;font-size:15px}nav b{letter-spacing:.03em}nav a,a{color:#284cc3;text-decoration:none}
.hero{background:#10294f;color:white;padding:30px 34px;border-radius:20px;margin-top:26px}
.hero p{margin:6px 0 0;color:#c6d8fd}.hero small{color:#99e8d8}h1,h2,h3,p{margin:0}h1{font-size:34px}
.stats{margin-top:22px;border-top:1px solid #406088;padding-top:16px;display:grid;grid-template-columns:repeat(4,1fr)}
.stats b{display:block;color:white;font-size:25px}.stats div{color:#c6d8fd;font-size:14px}
article,.index{margin:22px 0;padding:26px 30px;background:white;border:1px solid #d9e2ef;border-radius:16px;scroll-margin-top:14px}
.index a{display:grid;grid-template-columns:70px 1fr 1fr 120px;align-items:center;padding:11px 0;border-top:1px solid #e5eaf3;gap:12px}
.index a:hover{background:#f6f9ff}.index a b:last-child{text-align:right}h2{font-size:23px;line-height:1.4}
small,.sub,footer{color:#516887;font-size:14px}.ok{color:#02725c}.warn{color:#a94708}.metric{font-size:18px;white-space:nowrap}
h3{font-size:16px;margin:18px 0 6px}.source,.review{background:#f2f6ff;padding:15px 18px;border-radius:10px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:26px}.work{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.8}
.review{background:#f0f9f7;margin-top:14px}.review b{color:#007466}.mark{border-left:3px solid #d49943;padding-left:14px;margin-top:14px}
.rule{display:grid;grid-template-columns:minmax(0,1fr) 58px 62px;gap:10px;border-top:1px solid #e4eaf1;padding:9px 0;align-items:center}
.rule b,.rule span{text-align:right}.sub{margin:10px 0}summary{color:#274ebc;cursor:pointer}details{margin-top:12px}
footer{padding-bottom:36px}small{overflow-wrap:anywhere}.index h3{margin-top:0}
@media(max-width:720px){main,nav{padding:0 14px}.hero,article,.index{padding:17px}h1{font-size:24px}h2{font-size:19px}
.stats{grid-template-columns:1fr 1fr}.grid{grid-template-columns:1fr;gap:0}.heading{flex-wrap:wrap}.rule{grid-template-columns:1fr 40px 48px;font-size:14px}
.index a{grid-template-columns:46px 1fr max-content;font-size:14px;gap:6px}.index a b:last-child{font-size:13px;white-space:nowrap}.index a .sub{grid-column:2/-1;grid-row:2;margin:0}nav{font-size:13px}}
@media print{article{break-before:page}.hero{background:white;color:#142949}.hero p,.stats b,.stats div,.hero small{color:#142949}body{background:white}.rule,.review{break-inside:avoid}}
"""


def render(data, path):
    records = data["records"]
    done = [r for r in records if "trial" in r]
    total = len({r["entry"]["id"] for r in records})
    multiple = any(r.get("round", 1) > 1 for r in records)
    banner = {
        "synthetic": "离线模拟 · 录制译稿与模拟用量，不代表实时推理性能",
        "catalog": "题库预览 · 未发题",
    }.get(data["mode"], "练习试测")
    target = escape(data["target"])
    notes = data["notes"] or {}
    origin = data["origin"]
    stream = " · ".join(
        f"{escape(s['tool'])}　{s['success']}/{s['requests']} 成功" for s in data["streams"]
    )

    def stats(label, v):
        return f"<div>{label}<b>{v}</b></div>"

    metrics = (
        stats("题库题数", total)
        + stats("参考与变体校验", f"{total * 3}/{total * 3}")
        + stats("已判分试次", sum("actual" in r for r in done))
        + stats(
            "合格 / 已发试次",
            f"{sum(t['qualified'] is True for t in done)}/{len(done)}" if done else "未试测",
        )
    )
    links = []
    cards = []
    highlights = []
    for r in records:
        e = r["entry"]
        source = r["source"]
        lang = "中译英" if e["target"] == "en" else "中译日"
        status = "未试测"
        color = ""
        work = ""
        if "failure" in r:
            color = "warn"
            status = "未判分"
            work = f'<div><h3>交付失败</h3><p class="warn">{escape(r["failure"])}</p></div>'
        if "actual" in r:
            color = "ok" if r["qualified"] else "warn"
            status = f"{r['points']} 分 · " + (
                "合格" if r["qualified"] else "未合格" if r["qualified"] is False else "待核"
            )
            work = f'<div><h3>{target} 交付 · {r["elapsed"]} 秒，含排队</h3><p class="work">{escape(r["actual"].strip())}</p></div>'
        key = e["id"]
        title = escape(e["title"])
        if multiple and "trial" in r:
            key += f".r{r['round']}"
            title += f" · 第 {r['round']} 轮"
        focus = escape(e["focus"])
        links.append(
            f'<a href="#{key}"><small>{key.upper()}</small><b>{title}</b><span class="sub">{lang} · {focus}</span><b class="{color}">{status}</b></a>'
        )
        terms = "　·　".join(escape(k) + " → " + escape(v) for k, v in source["glossary"].items())
        scores = []
        for i, c in enumerate(r["rubric"]["criteria"]):
            hits = "—"
            if "details" in r:
                mark = r["details"][i]
                hits = f'<b class="{"ok" if mark["passed"] else "warn"}">{mark["points"]} 分</b>'
            scores.append(
                f'<div class="rule"><div>{escape(c["label"])}{" <small>必过</small>" if c.get("required") else ""}</div><span>{c["weight"]} 分</span>{hits}</div>'
            )
        check = r["checks"]

        def swap(pair):
            return " → ".join(escape(x) for x in pair)

        changes = (
            f"等价表达通过 · {swap(check['variant'])}<br>错误变体被拒 · {swap(check['fault']['swap'])}"
        )
        review = ""
        if "actual" in r and (not r["accounting"] or not r["integrity"]):
            issues=escape("。".join(r["problems"])) or "轨迹或完整性检查未通过"
            review+=f'<p class="mark"><b>计量或轨迹异常</b>　{issues}</p>'
        if "note" in r:
            review += f'<p class="review"><b>Codex 初审　</b>{escape(r["note"])}</p>'
        if "opinion" in r:
            op = r["opinion"]
            verdict = {"pass": "通过", "fail": "未通过", "unsure": "待核"}[op["verdict"]]
            review += f'<p class="review"><b>语义复核 · {verdict} · {escape(op["reviewer"])}</b>　{escape(op["reason"])}<br>原文引证　{escape(op["evidence"])}<br>仅供评审参考，未改动规则得分。</p>'
        if "recheck" in r:
            rr = r["recheck"]
            proposal = rr["proposal"]
            highlights.append(
                f'<p class="mark"><b>{key.upper()} 评分待复核</b>　补充同义表达后，同一份译稿由 {r["points"]} 分变为 {rr["points"]} 分。首测统计保持原值。</p>'
            )
            review += f'<p class="mark"><b>离线复核 · {rr["points"]} 分</b>　补充同义表达后，以下错误变体仍被拒绝。<br>{swap(proposal["counterexample"])}<br>此复核使用同一份译文，未改写首测记录。</p>'
        cards.append(f"""<article id="{key}">
        <div class="heading"><small>{key.upper()}　/　{lang}　·　{escape(source["style"])}　·　{e["chunks"]} 段模型输入</small><a href="#list">返回目录 ↑</a></div>
        <div class="heading"><h2>{title}</h2><b class="metric {color}">{status}</b></div>
        <p class="sub">{focus}　·　{terms}</p>
        <div class="source work">{escape(source["text"])}</div>
        <div class="grid"><div><h3>{escape(origin["author"])} 参考译文</h3><p class="work">{escape(r["reference"])}</p></div>{work}</div>
        <p class="sub">答案要点　{escape(r["summary"])}</p>
        <h3>逐项评分</h3>{"".join(scores)}{review}
        <p class="sub">人工复核要点　{escape(r["rubric"]["manual"])}</p>
        <details><summary>查看出题校验样例</summary>{changes}</details></article>""")
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
    <title>TaskForge 翻译题库与试测报告</title><style>{STYLE}</style></head><body>
    <header><nav><b>GAAC　/　TaskForge</b><span>评审用 · 含参考答案</span></nav></header>
    <main><div class="hero"><small>TASKFORGE　 /　{escape(data["version"])}　·　{escape(notes.get("date", origin.get("date", "")))}</small>
    <h1>翻译练习题库与试测报告</h1><p>{banner}　{escape(data["model"])}</p><p>参考作品　{escape(origin["author"])} · {escape(origin["model"])}</p>
    <p>{escape(notes.get("device", ""))}</p><div class="stats">{metrics}</div></div>
    <div class="index" id="list"><h3>逐题对照</h3>{"".join(links)}
{"".join(highlights)}
    <p class="sub">练习规则满分 100，至少 80 分且全部必过项通过，还需满足文件、计量和轨迹要求。每项按词组或顺序检查，命中得满分，否则得零分。规则分不能代表完整翻译质量。每题含参考、等价表达和错误变体三项校验。</p>
    <p>{stream}</p><p class="sub">{escape(notes.get("path", ""))}</p></div>
    {"".join(cards)}<footer>L0 练习记录 · 未人工签核 · 题库摘要 {data["index"][:16]}</footer></main></body></html>"""
    save_html(path, html)
