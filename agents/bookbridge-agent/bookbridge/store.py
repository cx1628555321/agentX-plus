import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .chunking import split_text


def now():
    return datetime.now(timezone.utc).isoformat()


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


class Store:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "bookbridge.sqlite3"
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
                  target TEXT NOT NULL, style TEXT NOT NULL, glossary TEXT NOT NULL,
                  chunk_chars INTEGER NOT NULL, status TEXT NOT NULL, error TEXT,
                  pause_requested INTEGER DEFAULT 0, cancel_requested INTEGER DEFAULT 0,
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                  archived INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS chunks (
                  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                  idx INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
                  source TEXT NOT NULL, heading TEXT NOT NULL, translation TEXT DEFAULT '',
                  status TEXT DEFAULT 'pending', issues TEXT DEFAULT '[]',
                  attempts INTEGER DEFAULT 0, edited INTEGER DEFAULT 0,
                  PRIMARY KEY(job_id, idx));
                CREATE TABLE IF NOT EXISTS calls (
                  id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                  chunk_idx INTEGER NOT NULL, stage TEXT NOT NULL, model TEXT NOT NULL,
                  started_at TEXT NOT NULL, finished_at TEXT, latency_ms REAL,
                  status TEXT NOT NULL, prompt_tokens INTEGER, completion_tokens INTEGER,
                  finish_reason TEXT, request_id TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                  at TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL);
            """)
            if "archived" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, payload):
        job_id, timestamp = uuid.uuid4().hex, now()
        chunks = split_text(payload.text, payload.chunk_chars)
        with self.connect() as db:
            db.execute("INSERT INTO jobs(id,title,source,target,style,glossary,chunk_chars,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (job_id, payload.title, payload.text, payload.target, payload.style,
                        dumps(payload.glossary), payload.chunk_chars, "queued", timestamp, timestamp))
            db.executemany("INSERT INTO chunks(job_id,idx,start,end,source,heading) VALUES(?,?,?,?,?,?)",
                           [(job_id, c["idx"], c["start"], c["end"], c["source"], c["heading"]) for c in chunks])
        self.event(job_id, "planned", f"已建立任务，原文 {len(payload.text)} 字，共 {len(chunks)} 个片段")
        return job_id

    def get(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            result["glossary"] = json.loads(result["glossary"])
            chunks = [dict(r) for r in db.execute("SELECT idx,start,end,heading,status,issues,attempts,edited FROM chunks WHERE job_id=? ORDER BY idx", (job_id,))]
            for c in chunks:
                c["issues"] = json.loads(c["issues"])
            result["chunks"] = chunks
            result["total"] = len(chunks)
            result["done"] = sum(c["status"] in ("done", "needs_review") for c in chunks)
            result["warnings"] = sum(bool(c["issues"]) for c in chunks)
            result["source_chars"] = len(result.pop("source"))
            result["usage"] = dict(db.execute("SELECT COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, SUM(CASE WHEN prompt_tokens IS NULL OR completion_tokens IS NULL THEN 1 ELSE 0 END) AS unknown_usage_calls FROM calls WHERE job_id=?", (job_id,)).fetchone())
            return result

    def list_jobs(self, archived=False):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT j.id,j.title,j.target,j.status,j.archived,j.created_at,j.updated_at,COUNT(c.idx) AS total,COALESCE(SUM(c.status IN ('done','needs_review')),0) AS done FROM jobs j LEFT JOIN chunks c ON j.id=c.job_id WHERE j.archived=? GROUP BY j.id ORDER BY j.created_at DESC LIMIT 100", (int(archived),))]

    def set_archived(self, job_id, archived):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            if archived and row["status"] in ("queued", "running"):
                raise ValueError("请先暂停翻译，再归档译稿")
            db.execute("UPDATE jobs SET archived=?,updated_at=? WHERE id=?", (int(archived), now(), job_id))

    def chunk(self, job_id, idx):
        with self.connect() as db:
            row = db.execute("SELECT * FROM chunks WHERE job_id=? AND idx=?", (job_id, idx)).fetchone()
            if row:
                value = dict(row)
                value["issues"] = json.loads(value["issues"])
                return value
        return None

    def completed_text(self, job_id):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM chunks WHERE job_id=? ORDER BY idx", (job_id,))]

    def stop_flags(self, job_id):
        with self.connect() as db:
            return dict(db.execute("SELECT pause_requested,cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone())

    def update_job(self, job_id, **fields):
        allowed = {"status", "error", "pause_requested", "cancel_requested"}
        if not fields.keys() <= allowed:
            raise ValueError("invalid field")
        fields["updated_at"] = now()
        with self.connect() as db:
            db.execute(f"UPDATE jobs SET {','.join(k+'=?' for k in fields)} WHERE id=?", (*fields.values(), job_id))

    def claim(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?", (now(), row["id"]))
                return row["id"]
        return None

    def recover(self):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='paused',error='服务重启，已保留进度，请点击继续',updated_at=? WHERE status='running'", (now(),))
            db.execute("UPDATE calls SET status='interrupted',finished_at=?,error='服务在响应落盘前中断，用量未知' WHERE status='started'", (now(),))

    def save_chunk(self, job_id, idx, translation, issues, attempts):
        with self.connect() as db:
            db.execute("UPDATE chunks SET translation=?,issues=?,attempts=attempts+?,status=? WHERE job_id=? AND idx=?",
                       (translation, dumps(issues), attempts, "needs_review" if issues else "done", job_id, idx))
            db.execute("UPDATE jobs SET updated_at=? WHERE id=?", (now(), job_id))

    def control(self, job_id, action):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            status = row["status"]
            if action == "pause" and status in ("queued", "running"):
                db.execute("UPDATE jobs SET pause_requested=1,status=?,updated_at=? WHERE id=?",
                           ("paused" if status == "queued" else status, now(), job_id))
            elif action == "resume" and status in ("paused", "failed"):
                db.execute("UPDATE jobs SET status='queued',archived=0,pause_requested=0,cancel_requested=0,error=NULL,updated_at=? WHERE id=?", (now(), job_id))
            elif action == "cancel" and status in ("queued", "running", "paused", "failed"):
                db.execute("UPDATE jobs SET cancel_requested=1,status=?,updated_at=? WHERE id=?", (status if status == "running" else "cancelled", now(), job_id))
            else:
                raise ValueError(f"当前状态 {status} 不能执行 {action}")
        self.event(job_id, action, {"pause": "请求暂停（当前片段完成后生效）", "resume": "已加入队列，将从未完成片段继续", "cancel": "请求取消，保留已完成译稿"}[action])

    def edit_chunk(self, job_id, idx, translation):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise KeyError(job_id)
            if job["status"] in ("running", "queued"):
                raise ValueError("请暂停任务后再编辑译稿")
            row = db.execute("SELECT translation FROM chunks WHERE job_id=? AND idx=?", (job_id, idx)).fetchone()
            if not row or not row["translation"]:
                raise ValueError("该片段尚无可校订译稿")
            db.execute("UPDATE chunks SET translation=?,issues='[]',status='done',edited=1 WHERE job_id=? AND idx=?", (translation, job_id, idx))
            if job["status"] == "completed_with_warnings" and not db.execute("SELECT 1 FROM chunks WHERE job_id=? AND status='needs_review'", (job_id,)).fetchone():
                db.execute("UPDATE jobs SET status='completed',updated_at=? WHERE id=?", (now(), job_id))
        self.event(job_id, "edited", f"用户保存了片段 {idx + 1} 的校订译文")

    def event(self, job_id, kind, message):
        with self.connect() as db:
            db.execute("INSERT INTO events(job_id,at,kind,message) VALUES(?,?,?,?)", (job_id, now(), kind, message))

    def events(self, job_id, after=0):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT id,at,kind,message FROM events WHERE job_id=? AND id>? ORDER BY id LIMIT 300", (job_id, after))]

    def start_call(self, job_id, idx, stage, model):
        call_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute("INSERT INTO calls(id,job_id,chunk_idx,stage,model,started_at,status) VALUES(?,?,?,?,?,?,'started')", (call_id, job_id, idx, stage, model, now()))
        return call_id

    def finish_call(self, call_id, latency_ms, *, usage=None, finish_reason=None, request_id=None, error=None):
        usage = usage or {}
        with self.connect() as db:
            db.execute("UPDATE calls SET finished_at=?,latency_ms=?,status=?,prompt_tokens=?,completion_tokens=?,finish_reason=?,request_id=?,error=? WHERE id=?",
                       (now(), latency_ms, "error" if error else "ok", usage.get("prompt_tokens"), usage.get("completion_tokens"), finish_reason, request_id, error, call_id))

    def calls(self, job_id):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM calls WHERE job_id=? ORDER BY started_at", (job_id,))]

    def delete(self, job_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            if row["status"] in ("running", "queued"):
                raise ValueError("请先暂停或取消任务")
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
