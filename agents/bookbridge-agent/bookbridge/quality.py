import re


def inspect_translation(source, translation, target, glossary, finish_reason):
    issues = []

    def add(code, message, severity="warning"):
        issues.append({"code": code, "message": message, "severity": severity})

    if not translation.strip():
        add("empty", "译文为空", "error")
        return issues
    if finish_reason != "stop":
        add("unfinished", f"模型未正常结束（{finish_reason}），译文可能截断", "error")
    if translation.strip() == source.strip() and re.search(r"[\u4e00-\u9fff]", source):
        add("copied_source", "译文与中文原文相同", "error")
    if "<think>" in translation or "</think>" in translation:
        add("reasoning_leak", "输出含未清除的思考标记", "error")
    if target == "en":
        cjk = len(re.findall(r"[\u4e00-\u9fff]", translation))
        if cjk / max(1, len(translation)) > 0.25:
            add("untranslated", "英文译稿含大量中文，需核对是否漏译", "error")
    numbers = set(re.findall(r"\d+(?:\.\d+)?", source))
    missing = sorted(numbers - set(re.findall(r"\d+(?:\.\d+)?", translation)))
    if missing:
        add("numbers", "需核对数字保留：" + "、".join(missing[:12]))
    for key, value in glossary.items():
        if key in source and value.casefold() not in translation.casefold():
            add("glossary", f"未找到约定译法：{key} = {value}")
    if len(source.strip()) >= 80:
        ratio = len(translation.strip()) / len(source.strip())
        if ratio < 0.45 or ratio > 5:
            add("length", "译文长度异常，需检查遗漏或重复")
    paragraphs = len(re.split(r"\n\s*\n", source.strip()))
    translated_paragraphs = len(re.split(r"\n\s*\n", translation.strip()))
    if paragraphs >= 2 and paragraphs != translated_paragraphs:
        add("paragraphs", f"原文 {paragraphs} 段、译文 {translated_paragraphs} 段，请核对段落")
    sentences = re.split(r"(?<=[.!?。！？])\s+", translation)
    if len(sentences) >= 5 and len(set(sentences)) < len(sentences) * 0.5:
        add("repetition", "译文存在大量重复句子", "error")
    return issues
