"""Local independent judges for the laboratory tasks. No model calls or execution of workbook code."""

import json
import re
import sys
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from axplus.common import rows
from axplus.rubric import inspect_cell
from tools.bookbridge.adapter import assess


def translation(item):
    grade = assess(item)
    task = item["task"]
    dest = task["deliverables"][0]["path"]
    text = (Path(item["out"]) / dest).read_text()
    rules = {
        "scene": [("blue box", r"blue (?:box|case)"), ("letter", r"letter")],
        "glossary": [("lamp count", r"(?:12|twelve)\s+(?:lamps|lanterns)")],
        "chapters": [
            ("nine pears", r"(?:9|nine)\s+pears"),
            ("letter origin", r"\bpockets?\b"),
            ("umbrella", r"umbrella"),
        ],
    }
    suite = rules[task["task_id"].rsplit("-", 1)[1]]
    evidence = [
        dict(id=name, passed=bool(re.search(pattern, text, re.I)))
        for name, pattern in suite
    ]
    grade.update(
        scorer="bookbridge-practice-detail-v2", original_score=grade["quality_score"]
    )
    grade["criteria"].extend(evidence)
    grade["quality_pass"] = (
        all(x["passed"] for x in evidence) and grade.get("quality_pass") is not False
    )
    return grade


def slide(path, values):
    with ZipFile(path) as z:
        xml = ET.fromstring(z.read("ppt/slides/slide1.xml"))
        size = ET.fromstring(z.read("ppt/presentation.xml")).find("{*}sldSz")
        width, height = [int(size.get(k)) for k in ("cx", "cy")]
        title = " ".join(t.text or "" for t in xml.findall(".//{*}sp//{*}t"))
        rects = []
        for obj in xml.findall(".//{*}sp") + xml.findall(".//{*}graphicFrame"):
            tr = obj.find(".//{*}xfrm")
            off, ext = tr.find("{*}off"), tr.find("{*}ext")
            x, y = int(off.get("x")), int(off.get("y"))
            rects.append((x, y, x + int(ext.get("cx")), y + int(ext.get("cy"))))
        layout = len(rects) == 2 and all(
            0 <= x < u <= width and 0 <= y < v <= height for x, y, u, v in rects
        )
        if layout:
            a, b = rects
            layout = a[3] <= b[1] or a[2] <= b[0] or b[3] <= a[1] or b[2] <= a[0]
        chart = ET.fromstring(z.read("ppt/charts/chart1.xml"))
        nums = [float(n.text) for n in chart.findall(".//{*}val//{*}pt/{*}v")]
        labels = [s.text for s in chart.findall(".//{*}cat//{*}pt/{*}v")]
        embedded = [
            k
            for k in z.namelist()
            if k.startswith("ppt/embeddings/") and k.endswith(".xlsx")
        ]
        linked = len(embedded) == 1 and chart.find(".//{*}externalData") is not None
        if linked:
            book = BytesIO(z.read(embedded[0]))
            linked = all(
                float(inspect_cell(book, 1, k)[0]) == v
                for k, v in zip(["B2", "B3"], values)
            )
        return dict(
            layout=layout,
            chart=(nums == values and labels == ["Q1", "Q2"]),
            embedded_data=linked,
            editable_title=bool(title) and len(title) <= 65,
            headline=claim(title, values),
        )


def finance(path, values):
    a, b = [float(inspect_cell(path, 1, k)[0]) for k in ("B2", "B3")]
    total, formula = inspect_cell(path, 1, "B4")

    # Only the known SUM range or explicit pairwise addition is permitted.
    def recalc(x, y):
        if formula == "SUM(B2:B3)":
            return sum([x, y])
        if formula == "B2+B3":
            return x + y
        return None

    return dict(
        amounts=([a, b] == values),
        cache=float(total) == sum(values),
        formula=recalc(a, b) == sum(values),
        modified_input=recalc(a + 7, b) == sum(values) + 7,
    )


def claim(text, values):
    direction = (
        r"\b(?:increas\w*|up|grew|ris\w*|rose|grow\w*|gain\w*|climb\w*|jump\w*|higher|surge\w*)\b"
        if values[1] > values[0]
        else r"\b(?:decreas\w*|down|fell|drop\w*|declin\w*|lower)\b"
    )
    return all(re.search(rf"\b{x}\b", text) for x in values) and bool(
        re.search(direction, text, re.I)
    )


def office(item):
    task = item["task"]
    out = Path(item["out"])
    spec = task["grading"]["reference"]
    values = spec["values"]
    checks = {"source_read": False}
    for r in rows(out.parent / "gateway/requests.jsonl"):
        if (
            r["kind"] != "search"
            or r["status"] != "ok"
            or r["session_id"] != item["trial"]
            or r["path"] != "/read"
        ):
            continue
        record = json.loads(
            (out.parent / "gateway/search" / (r["id"] + ".json")).read_text()
        )
        if json.loads(record["request"]).get("id") == task["task_id"] and json.loads(
            record["response"]
        ) == {"text": spec["text"], "url": spec["url"]}:
            checks["source_read"] = True
    try:
        if task["track"] == "ppt":
            checks.update(slide(out / "orders.pptx", values))
        else:
            text = (out / "result.md").read_text()
            checks.update(
                headline=claim(text.splitlines()[0], values),
                total=f"Total {sum(values)} orders" in text,
                evidence=any(
                    spec["url"] in line
                    and f"Q1 {values[0]} orders" in line
                    and f"Q2 {values[1]} orders" in line
                    for line in text.splitlines()
                ),
            )
            if task["track"] == "finance":
                checks.update(finance(out / "orders.xlsx", values))
    except (AttributeError, ValueError, TypeError, IndexError, KeyError, ET.ParseError):
        checks["readable"] = False
    return dict(
        quality_score=100 * sum(checks.values()) / len(checks),
        scorer="local-orders-v1",
        native_pass=all(checks.values()),
        quality_pass=all(checks.values()),
        criteria=[dict(id=k, passed=v) for k, v in checks.items()],
    )


if __name__ == "__main__":
    print(
        json.dumps(
            {"translation": translation, "office": office}[sys.argv[1]](
                json.load(sys.stdin)
            )
        )
    )
