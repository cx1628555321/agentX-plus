"""Practice agent. Fetch a local source, extract its facts via Qwen, produce an editable artifact."""

import json
import os
import urllib.request
from pathlib import Path


def post(url, body):
    req = urllib.request.Request(
        url,
        json.dumps(body).encode(),
        {"Content-Type": "application/json", "Authorization": "Bearer gaac"},
    )
    with urllib.request.urlopen(req, timeout=20) as f:
        return json.load(f)


def present(path, title, values):
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches, Pt

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    text = slide.shapes.add_textbox(
        Inches(0.6), Inches(0.4), Inches(8.8), Inches(1.2)
    ).text_frame
    text.word_wrap = True
    p = text.paragraphs[0]
    p.text = title
    p.font.size = Pt(24)
    p.font.color.rgb = RGBColor(12, 60, 89)
    chart = CategoryChartData()
    chart.categories = ["Q1", "Q2"]
    chart.add_series("Orders", values)
    obj = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        Inches(0.6),
        Inches(2),
        Inches(8.7),
        Inches(4.75),
        chart,
    ).chart
    obj.has_legend = False
    obj.plots[0].has_data_labels = True
    deck.save(path)


def finance(path, values):
    import xlsxwriter

    with xlsxwriter.Workbook(str(path)) as doc:
        sh = doc.add_worksheet("Orders")
        sh.set_column(0, 1, 18)
        sh.write_row(
            "A1",
            ["Quarter", "Orders"],
            doc.add_format({"bold": True, "bg_color": "#ACDCE3"}),
        )
        sh.write_column("A2", ["Q1", "Q2", "Total"])
        sh.write_column("B2", values)
        sh.write_formula("B4", "=SUM(B2:B3)", None, sum(values))


def main():
    task = json.loads(Path(os.environ["GAAC_TASK_PATH"]).read_text())
    root = Path(os.environ["GAAC_OUTPUT_DIR"])
    source = post(os.environ["GAAC_SEARCH_URL"] + "/read", dict(id=task["task_id"]))
    prompt = (
        task["prompt"]
        + "\n"
        + source["text"]
        + '\nReturn only JSON {"q1":integer,"q2":integer,"headline":"short English finding under 45 characters mentioning both numbers and the direction of change"}.'
    )
    response = post(
        os.environ["OPENAI_BASE_URL"] + "/chat/completions",
        dict(
            model=os.environ["OPENAI_MODEL"],
            temperature=0,
            max_tokens=130,
            stream=False,
            chat_template_kwargs={"enable_thinking": False},
            response_format={"type": "json_object"},
            messages=[dict(role="user", content=prompt)],
        ),
    )
    facts = json.loads(response["choices"][0]["message"]["content"])
    vals = [facts["q1"], facts["q2"]]
    if not all(type(x) is int for x in vals):
        raise ValueError("invalid numbers")
    title = facts["headline"]
    if task["track"] == "ppt":
        present(root / "orders.pptx", title, vals)
    else:
        if task["track"] == "finance":
            finance(root / "orders.xlsx", vals)
        (root / "result.md").write_text(
            f"# {title}\n\nQ1 {vals[0]} orders. Q2 {vals[1]} orders. Total {sum(vals)} orders. {source['url']}\n"
        )
    Path(os.environ["GAAC_READY"]).touch()


if __name__ == "__main__":
    main()
