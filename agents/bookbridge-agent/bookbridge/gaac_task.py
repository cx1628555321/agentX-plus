"""Run one GAAC translation practice task in the Runner's foreground process."""

import argparse
import asyncio
import json
import math
import os
import sys
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit

from pydantic import ValidationError

from .config import Settings
from .model import ModelClient
from .schemas import JobCreate
from .store import Store
from .worker import Worker


def relative_name(value):
    if not isinstance(value, str) or "\\" in value or "\x00" in value:
        raise ValueError("题目路径必须是相对 POSIX 路径")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("题目路径不得为绝对路径，或包含空路径段、. 或 ..")
    return PurePosixPath(*parts)


def load_task(path):
    path = path.resolve(strict=True)
    task = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(task, dict) or task.get("schema") != "gaac-task/1":
        raise ValueError("题目须声明 schema 为 gaac-task/1")
    if task.get("task_set") != "practice" or task.get("needs_search") is not False:
        raise ValueError("此入口仅支持明确不需要检索的 BookBridge 翻译练习题")
    if not isinstance(task.get("task_id"), str) or not task["task_id"]:
        raise ValueError("题目缺少 task_id")
    seconds = task.get("time_limit_s")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("time_limit_s 须为正数")

    deliverables = task.get("deliverables")
    if not isinstance(deliverables, list) or len(deliverables) != 1:
        raise ValueError("翻译练习题须声明恰好一份 Markdown 译稿")
    spec = deliverables[0]
    if not isinstance(spec, dict) or spec.get("kind") != "md":
        raise ValueError("交付物 kind 须为 md")
    output = relative_name(spec.get("path"))
    if output.suffix != ".md":
        raise ValueError("译稿路径须以 .md 结尾")
    min_bytes = spec.get("min_bytes", 1)
    if type(min_bytes) is not int or min_bytes < 1:
        raise ValueError("min_bytes 须为正整数")

    prompt = task.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("题目缺少 prompt")
    inputs = task.get("inputs", [])
    if not isinstance(inputs, list) or len(inputs) > 1:
        raise ValueError("inputs 只支持一个翻译请求 JSON 附件")
    if inputs:
        source = (path.parent / relative_name(inputs[0])).resolve(strict=True)
        if not source.is_relative_to(path.parent) or source.suffix != ".json" or not source.is_file():
            raise ValueError("翻译请求须为题目目录内的 .json 文件")
        prompt = source.read_text(encoding="utf-8")
    try:
        payload = JobCreate.model_validate_json(prompt)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, e["loc"])) or "JSON" for e in exc.errors(include_input=False))
        raise ValueError(f"翻译请求格式错误，请检查字段（{fields}）") from None
    return payload, output, min_bytes, seconds


def gateway_settings(data_dir, env):
    address = env.get("OPENAI_BASE_URL", "").strip().rstrip("/")
    model = env.get("OPENAI_MODEL", "").strip()
    parsed = urlsplit(address)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.path.endswith("/v1")
            or parsed.username is not None or parsed.query or parsed.fragment):
        raise ValueError("请由 gaac-data 注入有效的 OPENAI_BASE_URL（以 /v1 结尾）")
    if not model:
        raise ValueError("请由 gaac-data 注入 OPENAI_MODEL")
    template = env.get("BOOKBRIDGE_GAAC_QWEN_NO_THINKING", "0")
    if template not in {"0", "1"}:
        raise ValueError("BOOKBRIDGE_GAAC_QWEN_NO_THINKING 只接受 0 或 1")
    return Settings(
        data_dir=data_dir, model_url=address, model=model, api_key=env.get("OPENAI_API_KEY", ""),
        use_server_tokenizer=False, qwen_no_thinking=template == "1",
    )


def write_translation(out_dir, output, text, min_bytes):
    root = out_dir.resolve()
    dest = root / output
    if not dest.resolve().is_relative_to(root):
        raise ValueError("译稿路径超出 --out 目录")
    data = text.strip().encode("utf-8")
    if not data or len(data) + 1 < min_bytes:
        raise ValueError("译稿为空或未达到题目声明的最小字节数")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with NamedTemporaryFile(dir=dest.parent, prefix=".bookbridge-", delete=False) as f:
            tmp = Path(f.name)
            f.write(data + b"\n")
        tmp.replace(dest)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


async def run(task_path, out_dir, *, env=None, model_factory=ModelClient):
    payload, output, min_bytes, seconds = load_task(task_path)
    with TemporaryDirectory(prefix="bookbridge-gaac-") as data:
        settings = gateway_settings(Path(data), os.environ if env is None else env)
        store = Store(settings.data_dir)
        model = model_factory(settings, store)
        try:
            job_id = store.create(payload)
            store.claim()
            worker = Worker(settings, store, model)
            # No HTTP app or idle background worker. Runner owns this process.
            try:
                await asyncio.wait_for(worker.process(job_id), timeout=seconds)
            except asyncio.TimeoutError:
                raise ValueError("翻译超出题目时限") from None
            job = store.get(job_id)
            if job["status"] not in {"completed", "completed_with_warnings"} or job["done"] != job["total"]:
                raise ValueError(f"翻译未完整完成（{job['status']}，{job['done']}/{job['total']} 片段）")
            translation = "\n\n".join(chunk["translation"] for chunk in store.completed_text(job_id))
        finally:
            await model.close()
    write_translation(out_dir, output, translation, min_bytes)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行一道 BookBridge GAAC 翻译练习题")
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        output = asyncio.run(run(args.task, args.out))
    except (ValueError, OSError) as exc:
        print(f"BookBridge 评测任务失败：{exc}", file=sys.stderr)
        return 1
    print(f"已生成完整译稿 {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
