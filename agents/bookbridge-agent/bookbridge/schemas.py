from typing import Literal

from pydantic import BaseModel, Field, field_validator


class JobCreate(BaseModel):
    title: str = Field(default="未命名译稿", min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=1_000_000)
    target: Literal["en", "ja"] = "en"
    style: Literal["faithful", "literary", "plain"] = "faithful"
    chunk_chars: int = Field(default=500, ge=200, le=700)
    glossary: dict[str, str] = Field(default_factory=dict)

    @field_validator("text")
    @classmethod
    def meaningful_text(cls, value):
        value = value.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
        if not value.strip() or "\x00" in value:
            raise ValueError("请输入有效文本，不支持二进制内容")
        return value

    @field_validator("glossary")
    @classmethod
    def bounded_glossary(cls, value):
        if len(value) > 100:
            raise ValueError("术语最多 100 条")
        for source, target in value.items():
            if not source.strip() or not target.strip() or len(source) > 80 or len(target) > 120:
                raise ValueError("术语不能为空，原文最多 80 字，译文最多 120 字")
        return {k.strip(): v.strip() for k, v in value.items()}


class ChunkEdit(BaseModel):
    translation: str = Field(min_length=1, max_length=30000)
