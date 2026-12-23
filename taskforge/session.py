"""A file handoff to the current host agent. No login, child agent or network calls."""

import shlex
import sys
import tempfile
from pathlib import Path

from axplus.common import ROOT, digest, load, save

from .agent import EXAMPLES, build, fingerprint, require, saved_author, validate_plan
from .drivers import brief, search
from .grade import normalize
from .report import audit, render


def make_plan(args):
    if args.plan is not None:
        require(
            args.count is None and args.focus is None and args.target is None,
            "--plan 不能与 --count、--focus 或 --target 混用",
        )
        return load(args.plan)
    templates = load(EXAMPLES / "bookbridge-plan.json")["goals"]
    count = len(templates) if args.count is None else args.count
    require(count > 0, "题数应为正整数")
    goals = []
    for i in range(count):
        goal = dict(templates[i % len(templates)], id=f"q-{i + 1:02d}")
        if args.target:
            if goal["target"] != args.target:
                goal["focus"] = goal["focus"].removeprefix("中日翻译与")
            goal["target"] = args.target
        if args.focus is not None:
            goal.update(focus=args.focus)
        goals.append(goal)
    return {"version": "bookbridge-session-1", "goals": goals}


def open_session(args):
    plan = make_plan(args)
    validate_plan(plan)
    require(bool(args.materials) == bool(args.query), "--materials 与 --query 须同时使用")
    materials = search(args.materials, args.query) if args.materials else []
    request = brief(plan, materials)
    request["instruction"] += (
        "仅由当前会话完成，不另启模型。按 plan.goals 的 id、target、style 和 chunks 出题。"
        "多章时从第一行开始，用第一章、第二章等独立行分隔，章节前不加引言。"
        "每题 2 到 20 项正整数权重合计 100，至少一项必过。只将答卷写入同目录 responses.json。"
        "不得在题目、作者或模型字段中写入凭据。"
    )
    if args.out is None:
        base = ROOT / ".runs"
        base.mkdir(exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="session-", dir=base))
    else:
        folder = args.out.resolve()
        folder.mkdir(parents=True, exist_ok=False)
    save(folder / "request.json", request)
    save(folder / "session.json", {"schema": "taskforge/1", "request_hash": digest(request)})
    return resume(folder)


def publish(folder, request, answer):
    plan = request["plan"]
    origin, provider = saved_author(plan, answer)
    origin["origin"] = "current session"
    if request["materials"]:
        origin["materials"] = [
            {"source": m["source"], "digest": m["digest"]} for m in request["materials"]
        ]
    for row in answer["items"]:
        require(
            normalize(row["text"]) != normalize(request["example"]["text"]),
            f'{row["id"]} 请原创中文原文，不能照抄出题包示例',
        )
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "result"
        bank = stage / "bank"
        index = build(plan, provider, origin, bank, None)
        render(audit(bank), stage / "report.html")
        save(
            stage / "receipt.json",
            {
                "request": digest(request),
                "responses": digest(answer),
                "index": digest(index),
                "report": fingerprint(stage / "report.html"),
            },
        )
        stage.rename(folder / "result")


def resume(folder, finish=False):
    folder = folder.resolve(strict=True)
    request = load(folder / "request.json")
    require(
        load(folder / "session.json") == {"schema": "taskforge/1", "request_hash": digest(request)},
        "会话版本或出题包已变动，请使用原始文件",
    )
    validate_plan(request["plan"])
    responses = folder / "responses.json"
    result = folder / "result"
    info = {
        "session": str(folder),
        "count": len(request["plan"]["goals"]),
        "request": str(folder / "request.json"),
        "responses": str(responses),
        "status_command": shlex.join([sys.executable, "-B", str(ROOT), "status", str(folder)]),
        "finish_command": shlex.join([sys.executable, "-B", str(ROOT), "finish", str(folder)]),
    }
    if not finish and not result.exists():
        if responses.is_file():
            return dict(
                info, state="response_present", next="答卷已保存，尚未通过校验。执行 finish_command。"
            )
        return dict(
            info,
            state="awaiting_response",
            next="由当前 AI 读取 request，按要求将完整答卷写入 responses 路径，继续执行 finish_command。"
            "无需用户代写，也不要启动另一个 CLI 或 API。校验失败时修正答卷后重新 finish。",
        )
    require(responses.is_file() and not responses.is_symlink(), "请在会话内保存 responses.json 普通文件")
    answer = load(responses)
    if finish and not result.exists():
        publish(folder, request, answer)
    bank = result / "bank"
    report = result / "report.html"
    receipt = load(result / "receipt.json")
    require(
        receipt["request"] == digest(request)
        and receipt["responses"] == digest(answer)
        and receipt["index"] == digest(load(bank / "index.json"))
        and receipt["report"] == fingerprint(report),
        "已完成会话的输入或结果有变化，拒绝覆盖，请恢复原件或新建会话",
    )
    audit(bank)
    return dict(
        info,
        state="finished",
        bank=str(bank),
        report=str(report),
        next="向用户返回题库和含答案评审页路径。仅完成本地练习题库校验，未运行被测 Agent。",
    )
