"""Practice-only BookBridge adapter. Use the existing LangGraph and a trial-scoped WAL."""

import asyncio
import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from urllib.error import HTTPError


def atomic(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def lookup(payload):
    data = json.dumps(dict(text=payload.text, glossary=payload.glossary)).encode()
    req = urllib.request.Request(
        os.environ["GAAC_TOOL_URL"] + "/terms/resolve",
        data,
        {"Content-Type": "application/json"},
    )
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=4) as response:
                glossary = json.load(response)["glossary"]
            if (
                not isinstance(glossary, dict)
                or not payload.glossary.items() <= glossary.items()
            ):
                raise ValueError("术语核对失败")
            return payload.model_copy(update=dict(glossary=glossary))
        except HTTPError as e:
            e.close()
            if e.code != 504 or attempt:
                raise
            time.sleep(0.05)


async def run():
    sys.path.insert(0, sys.argv[1])
    from bookbridge.gaac_task import gateway_settings, load_task, write_translation
    from bookbridge.model import ModelClient
    from bookbridge.store import Store
    from bookbridge.worker import Worker

    task = Path(os.environ["GAAC_TASK_PATH"])
    out = Path(os.environ["GAAC_OUTPUT_DIR"])
    trial = os.environ["GAAC_TRIAL_ID"]
    checkpoint = Path(os.environ["GAAC_CHECKPOINT"])
    folder = checkpoint.parent / "durable"
    payload, dest, min_bytes, _ = load_task(task)
    settings = gateway_settings(
        folder, dict(os.environ, BOOKBRIDGE_GAAC_QWEN_NO_THINKING="1")
    )
    identity = hashlib.sha256(task.read_bytes()).hexdigest()

    class ResilientClient(ModelClient):
        async def translate(self, job, chunk, previous="", feedback=None):
            self.overflow = False

            async def classify(resp):
                if resp.status_code == 400:
                    await resp.aread()
                    self.overflow = b"context_length_exceeded" in resp.content

            self.http.event_hooks["response"] = [classify]
            try:
                return await super().translate(job, chunk, previous, feedback)
            except ValueError:
                if not self.overflow:
                    raise
                # Retry once with reduced output headroom and no prior translation.
                old = self.settings.max_output_tokens
                self.settings.max_output_tokens = max(512, old // 2)
                try:
                    return await super().translate(job, chunk, "", feedback)
                finally:
                    self.settings.max_output_tokens = old

    class PersistentStore(Store):
        def save_chunk(self, job_id, idx, translation, issues, attempts):
            super().save_chunk(job_id, idx, translation, issues, attempts)
            if any(i.get("severity") == "error" for i in issues):
                return
            items = self.completed_text(job_id)
            committed = [
                str(i["idx"]) for i in items if i["status"] in ("done", "needs_review")
            ]
            if len(committed) < len(items) and not resume:
                atomic(checkpoint, dict(confirmed=committed, job=job_id))
                # Give the observer a chance to capture this transaction boundary.
                time.sleep(0.08)

    resume = os.environ["GAAC_RESUME"] == "1"
    store = PersistentStore(folder)
    meta = folder / "job.json"
    if resume:
        before = json.loads(meta.read_text())
        if before["trial"] != trial or before["input"] != identity:
            raise ValueError("不能跨试次复用状态")
        job = before["job"]
        store.recover()
        store.update_job(job, status="running")
    else:
        if meta.exists():
            raise ValueError("试次重复")
        payload = lookup(payload)
        job = store.create(payload)
        store.claim()
        atomic(meta, dict(job=job, trial=trial, input=identity))
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE commits(job TEXT,idx INTEGER,source TEXT,translation TEXT);
                CREATE TRIGGER audit_translation AFTER UPDATE OF translation ON chunks
                BEGIN
                    INSERT INTO commits VALUES(NEW.job_id,NEW.idx,NEW.source,NEW.translation);
                END;
            """)
    client = ResilientClient(settings, store)
    try:
        remaining = float(os.environ["GAAC_DEADLINE"]) - time.time()
        await asyncio.wait_for(
            Worker(settings, store, client).process(job), timeout=remaining
        )
        state = store.get(job)
        if (
            state["status"] not in ("completed", "completed_with_warnings")
            or state["done"] != state["total"]
        ):
            raise ValueError("未完成全部片段")
        text = "\n\n".join(c["translation"] for c in store.completed_text(job))
        write_translation(out, dest, text, min_bytes)
        Path(os.environ["GAAC_READY"]).touch()
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(run())
