import asyncio
import fcntl
import logging

from .agent import build_graph


logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, settings, store, model):
        self.settings, self.store, self.model = settings, store, model
        self.graph = build_graph(model)
        self.task = None
        self.lock = None

    def start(self):
        self.lock = (self.settings.data_dir / "worker.lock").open("a+")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RuntimeError("同一数据目录已有 Worker，请使用单个 Uvicorn worker")
        self.store.recover()
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.lock:
            fcntl.flock(self.lock, fcntl.LOCK_UN)
            self.lock.close()

    async def run(self):
        while True:
            job_id = self.store.claim()
            if job_id:
                await self.process(job_id)
            else:
                await asyncio.sleep(self.settings.worker_poll)

    def requested_stop(self, job_id):
        job = self.store.stop_flags(job_id)
        if job["cancel_requested"]:
            self.store.update_job(job_id, status="cancelled")
            return True
        if job["pause_requested"]:
            self.store.update_job(job_id, status="paused")
            return True
        return False

    async def process(self, job_id):
        self.store.event(job_id, "running", "开始执行翻译工作流")
        try:
            job = self.store.get(job_id)
            previous = ""
            for chunk in self.store.completed_text(job_id):
                if self.requested_stop(job_id):
                    return
                if chunk["status"] in ("done", "needs_review"):
                    previous = chunk["translation"]
                    continue
                if not chunk["source"].strip():
                    self.store.save_chunk(job_id, chunk["idx"], chunk["source"], [], 0)
                    continue
                self.store.event(job_id, "translating", f"正在翻译片段 {chunk['idx'] + 1}/{job['total']}")
                state = await self.graph.ainvoke({"job": job, "chunk": chunk, "previous": previous}, config={"recursion_limit": 10})
                self.store.save_chunk(job_id, chunk["idx"], state["translation"], state["issues"], state["attempts"])
                if any(i["severity"] == "error" for i in state["issues"]):
                    with self.store.connect() as db:
                        db.execute("UPDATE chunks SET status='failed' WHERE job_id=? AND idx=?", (job_id, chunk["idx"]))
                    raise ValueError("片段质量检查未通过：" + "；".join(i["message"] for i in state["issues"]))
                previous = state["translation"]
                self.store.event(job_id, "chunk_done", f"片段 {chunk['idx'] + 1} 已保存" + ("，有待核对项" if state["issues"] else ""))
            if self.requested_stop(job_id):
                return
            latest = self.store.get(job_id)
            self.store.update_job(job_id, status="completed_with_warnings" if latest["warnings"] else "completed", error=None)
            self.store.event(job_id, "completed", "译稿已生成，请复核后使用")
        except asyncio.CancelledError:
            self.store.update_job(job_id, status="paused", error="服务停止，已保存进度，可继续")
            raise
        except Exception as exc:
            logger.exception("Translation job %s failed", job_id)
            if not self.requested_stop(job_id):
                self.store.update_job(job_id, status="failed", error=str(exc)[:600])
                self.store.event(job_id, "failed", str(exc)[:600])
