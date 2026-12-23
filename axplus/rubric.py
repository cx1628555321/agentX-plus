"""Deterministic objective checks on the submitted artifacts. No office macros are executed."""

import re
import xml.etree.ElementTree as ET
from math import isclose
from zipfile import ZipFile

from .metrics import number


def inspect_cell(path, sheet, address):
    with ZipFile(path) as book:
        part = ET.fromstring(book.read(f"xl/worksheets/sheet{int(sheet)}.xml"))
        for cell in part.iterfind(".//{*}c"):
            if cell.get("r") == address:
                value = cell.findtext("{*}v")
                formula = cell.findtext("{*}f")
                return value, formula
    return None, None


def evaluate(rule, file, info):
    kind = rule["type"]
    if kind in ("charts", "parts", "formulas", "editable_shapes", "links"):
        return info.get(kind, 0) >= rule["minimum"]
    if kind in ("numeric_cell", "formula"):
        val, formula = inspect_cell(file, rule["sheet"], rule["cell"])
        if kind == "formula":
            return bool(formula and re.fullmatch(rule["pattern"], formula, re.IGNORECASE))
        try:
            return isclose(
                float(val), float(rule["value"]), abs_tol=rule.get("tolerance", 0), rel_tol=0
            )
        except (TypeError, ValueError):
            return False
    if kind == "slide_text":
        with ZipFile(file) as book:
            slide = ET.fromstring(book.read(f"ppt/slides/slide{int(rule['slide'])}.xml"))
            return rule["value"] in " ".join(slide.itertext())
    text = file.read_text()
    if kind == "fact":
        return rule["value"] in text
    if kind == "citation":
        return any(
            rule["fact"] in line and rule["url"] in re.findall(r"https?://[^\s)\]]+", line)
            for line in text.splitlines()
        )
    raise ValueError("未知客观检查 " + kind)


def assess(spec, out, files):
    items = []
    for rule in spec["checks"]:
        name = rule["file"]
        if name not in files:
            raise ValueError("只能判定声明的交付物")
        weight = rule.get("weight", 1)
        if not number(weight) or not weight:
            raise ValueError("权重须为正数")
        try:
            passed = evaluate(rule, out / name, files[name])
        except (KeyError, ET.ParseError):
            passed = False
        items.append(
            dict(
                id=rule["id"],
                file=name,
                passed=passed,
                weight=weight,
                required=rule.get("required", False),
            )
        )
    if not items or len({x["id"] for x in items}) != len(items):
        raise ValueError("缺评分项或重复编号")
    score = 100 * sum(x["weight"] for x in items if x["passed"]) / sum(x["weight"] for x in items)
    required = [x for x in items if x["required"]]
    return dict(
        scorer="local-objective",
        criteria=items,
        quality_score=score,
        quality_pass=all(x["passed"] for x in required) if required else None,
    )
