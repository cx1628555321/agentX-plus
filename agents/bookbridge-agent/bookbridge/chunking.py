"""Lossless character offsets; paragraph and chapter boundaries win over size."""
import re


CHAPTER = re.compile(r"(?m)^(?:第[零〇一二三四五六七八九十百千万\d]+[章回卷部节].*|(?:序章|序言|前言|后记|尾声|楔子)\s*|#{1,3}\s+.+)$")


def split_text(text: str, limit: int = 500) -> list[dict]:
    if limit < 1:
        raise ValueError("limit must be positive")
    chunks, start = [], 0
    chapter_starts = {m.start() for m in CHAPTER.finditer(text)}
    while start < len(text):
        end = min(start + limit, len(text))
        upcoming = [p for p in chapter_starts if start < p <= end]
        if upcoming:
            end = min(upcoming)
        elif end < len(text):
            # Search only the second half: avoid creating tiny fragments.
            lower = start + max(1, limit // 2)
            candidates = [m.end() for m in re.finditer(r"\n\s*\n|[。！？!?；;]\s*|\n", text[lower:end])]
            if candidates:
                end = lower + candidates[-1]
        if end <= start:
            end = min(start + limit, len(text))
        source = text[start:end]
        heading = CHAPTER.match(source)
        chunks.append({"idx": len(chunks), "start": start, "end": end,
                       "source": source, "heading": heading.group(0).strip() if heading else ""})
        start = end
    return chunks


def decode_upload(content: bytes) -> tuple[str, str]:
    if b"\x00" in content:
        raise ValueError("不支持二进制或 UTF-16 文件，请转换为 UTF-8 TXT")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return content.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别文本编码，请转换为 UTF-8 TXT")
