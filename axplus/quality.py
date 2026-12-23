"""Per-task rubric, native artifact checks and GAAC trajectory adjudication."""

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .common import gaac, hook, rows, save
from .metrics import number
from .rubric import assess


def inspect_file(path):
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".pptx"):
        if suffix in (".txt", ".md"):
            text = path.read_text()
            return dict(valid=bool(text.strip()), links=len(set(re.findall(r"https?://[^\s)]+", text))))
        return dict(valid=path.stat().st_size > 0)
    try:
        with zipfile.ZipFile(path) as z:
            if sum(x.file_size for x in z.infolist()) > 256 * 1024**2:
                return dict(valid=False, error="unpacked_limit")
            ppt = suffix == ".pptx"
            main = "ppt/presentation.xml" if ppt else "xl/workbook.xml"
            ET.fromstring(z.read(main))
            ET.fromstring(z.read("[Content_Types].xml"))
            pattern = r"ppt/slides/slide\d+\.xml" if ppt else r"xl/worksheets/sheet\d+\.xml"
            parts = [ET.fromstring(z.read(n)) for n in z.namelist() if re.fullmatch(pattern, n)]
            tags = [e.tag.split("}")[-1] for part in parts for e in part.iter()]
            return dict(
                valid=bool(parts and ("sp" in tags if ppt else "c" in tags)),
                parts=len(parts),
                formulas=tags.count("f"),
                editable_shapes=tags.count("sp"),
                charts=sum(
                    bool(re.fullmatch(r"(xl|ppt)/charts/chart\d+.xml", n)) for n in z.namelist()
                ),
            )
    except (zipfile.BadZipFile, ET.ParseError, KeyError, RuntimeError):
        return dict(valid=False, error="invalid_ooxml")


def safe(name):
    p = Path(name)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise ValueError("交付路径越界")
    return name


def judge(folder, cfg, task, trial, proc):
    out = folder / "out"
    gw = folder / "gateway"
    track = task["track"]
    files = [safe(d["path"]) for d in task["deliverables"]]
    tree = gaac.audit_artifact_tree(out)
    if not tree["passed"] or out.is_symlink():
        raise ValueError("不合规制品树")
    check = gaac.check_contract(task, str(out), proc)
    file_info = {f: inspect_file(out / f) for f in files if (out / f).is_file()}
    expected = {".pptx"} if track == "ppt" else {".xlsx", ".md"} if track == "finance" else {".md"}
    native = expected <= {Path(x).suffix.lower() for x in file_info} and all(
        x["valid"] for x in file_info.values()
    )
    params = task.get("grading", {})
    threshold = params.get("pass_score", 60)
    grade = {}
    if check["ok"] and native:
        if cfg.get("graders", {}).get(track):
            grade = hook(
                {"judge": cfg["graders"][track]},
                "judge",
                dict(trial=trial, task=task, out=str(out), native=file_info),
            )
        elif params.get("kind") == "objective":
            grade = assess(params, out, file_info)
        elif params.get("kind") == "rubric":
            for c in params["checks"]:
                safe(c["file"])
            grade = gaac.grade(task, str(folder / "task.json"), str(out), str(folder))
    if type(grade.get("quality_pass")) not in (type(None), bool):
        raise ValueError("quality_pass 必须为布尔值")
    score = grade.get("quality_score")
    if score is not None and (not number(score) or score > 100):
        raise ValueError("判分器返回无效分数")
    outcome = "unknown" if score is None else "pass" if score >= threshold else "fail"
    raw = rows(gw / "requests.jsonl")
    reqs, _ = gaac.gs.reconcile_cached_omission([r for r in raw if r["session_id"] == trial], raw)
    accounting = gaac.check_accounting(reqs)
    sess = gaac.build_session(trial, task, track, reqs, str(gw), len(file_info), str(out), outcome)
    audit = gaac.audit(sess)
    integrity = len(reqs) == len(raw) and not any(r.get("integrity_flags") for r in reqs)
    eligible = check["ok"] and native and accounting["ok"] and integrity and audit["verdict"] == "valid"
    qualified = False
    if eligible:
        qualified = (
            None if score is None else (score >= threshold and grade.get("quality_pass") is not False)
        )
        if (
            track == "ppt"
            and (not cfg.get("graders", {}).get("ppt") or grade.get("quality_pass") is None)
            and qualified
        ):
            qualified = None
    accepted = qualified
    if qualified is True:
        # Independent grader validates editability, recomputation or citations.
        accepted = grade.get("native_pass")
        if type(accepted) not in (type(None), bool):
            raise ValueError("native_pass 应为布尔值")
    evidence = dict(
        contract=check,
        files=file_info,
        outputs=gaac.output_manifest(out),
        grade=grade,
        accounting=accounting,
        integrity=integrity,
        audit=audit,
        pass_score=threshold,
    )
    save(folder / "quality.json", evidence)
    return dict(
        qualified=qualified,
        accepted=accepted,
        score=score,
        verdict=audit["verdict"],
        criteria=grade.get("criteria", []),
        artifact_hashes=evidence["outputs"],
    )
