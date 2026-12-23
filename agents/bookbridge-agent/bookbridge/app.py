import json
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from . import __version__
from .chunking import decode_upload, split_text
from .config import Settings
from .model import ModelClient
from .schemas import ChunkEdit, JobCreate
from .store import Store
from .worker import Worker


def create_app(settings=None, *, model_factory=None, start_worker=True):
    settings = settings or Settings()
    store = Store(settings.data_dir)
    model = model_factory(settings, store) if model_factory else ModelClient(settings, store)
    worker = Worker(settings, store, model)

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            worker.start()
        try:
            yield
        finally:
            await worker.stop()
            await model.close()

    app = FastAPI(title="BookBridge · 书桥", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.store, app.state.worker = store, worker

    @app.middleware("http")
    async def limits_and_origin(request: Request, call_next):
        if request.method in ("POST", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "不允许跨站修改请求"}, status_code=403)
            maximum = settings.max_upload_bytes + 65536
            try:
                if int(request.headers.get("content-length", "0")) > maximum:
                    return JSONResponse({"detail": "请求过大，文件上限 8 MiB"}, status_code=413)
            except ValueError:
                return JSONResponse({"detail": "无效的 Content-Length"}, status_code=400)
            # Also bound chunked bodies; don't trust Content-Length alone.
            received = 0
            original_receive = request._receive

            async def receive():
                nonlocal received
                message = await original_receive()
                received += len(message.get("body", b""))
                if received > maximum:
                    raise HTTPException(413, "请求过大，文件上限 8 MiB")
                return message

            request._receive = receive
            # Read through the bounded receiver before FastAPI's JSON/form parser.
            # Otherwise the parser can turn a receive exception into generic 400.
            try:
                await request.body()
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": "；".join(f"{'.'.join(map(str,e['loc'][1:]))}: {e['msg']}" for e in exc.errors())}, status_code=422)

    def require_job(job_id):
        job = store.get(job_id)
        if not job:
            raise HTTPException(404, "任务不存在")
        return job

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "version": __version__, "worker": bool(worker.task and not worker.task.done()), "model": await model.health(), "limits": {"max_chars": settings.max_chars, "max_upload_bytes": settings.max_upload_bytes}}

    @app.get("/api/jobs")
    async def jobs(archived: bool = False):
        return {"jobs": store.list_jobs(archived=archived)}

    @app.post("/api/preview")
    async def preview(payload: JobCreate):
        chunks = split_text(payload.text, payload.chunk_chars)
        return {"source_chars": len(payload.text), "chunks": len(chunks), "headings": [c["heading"] for c in chunks if c["heading"]], "first_chunk": chunks[0]["source"]}

    @app.post("/api/jobs", status_code=201)
    async def create_job(payload: JobCreate):
        return require_job(store.create(payload))

    @app.post("/api/uploads", status_code=201)
    async def upload(request: Request):
        async with request.form(max_files=1, max_fields=8, max_part_size=settings.max_upload_bytes) as form:
            file = form.get("file")
            if not file or not hasattr(file, "read"):
                raise HTTPException(422, "请选择 TXT 文件")
            if Path(file.filename or "").suffix.lower() not in (".txt", ".text"):
                raise HTTPException(422, "仅支持 .txt / .text 电子书")
            content = await file.read(settings.max_upload_bytes + 1)
            if len(content) > settings.max_upload_bytes:
                raise HTTPException(413, "文件超过 8 MiB")
            try:
                text, encoding = decode_upload(content)
                payload = JobCreate(title=str(form.get("title") or Path(file.filename).stem)[:120], text=text,
                                    target=form.get("target", "en"), style=form.get("style", "faithful"),
                                    chunk_chars=form.get("chunk_chars", "500"), glossary=json.loads(form.get("glossary", "{}")))
            except (ValueError, ValidationError) as exc:
                raise HTTPException(422, str(exc)[:500]) from exc
            job_id = store.create(payload)
            store.event(job_id, "uploaded", f"已读取文本文件，编码 {encoding}")
            return require_job(job_id)

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str):
        return require_job(job_id)

    @app.get("/api/jobs/{job_id}/chunks/{idx}")
    async def get_chunk(job_id: str, idx: int):
        require_job(job_id)
        chunk = store.chunk(job_id, idx)
        if chunk is None:
            raise HTTPException(404, "片段不存在")
        return chunk

    @app.patch("/api/jobs/{job_id}/chunks/{idx}")
    async def edit_chunk(job_id: str, idx: int, payload: ChunkEdit):
        require_job(job_id)
        if not payload.translation.strip():
            raise HTTPException(422, "译文不能为空")
        try:
            store.edit_chunk(job_id, idx, payload.translation)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return store.chunk(job_id, idx)

    @app.post("/api/jobs/{job_id}/{action}")
    async def control_job(job_id: str, action: str):
        require_job(job_id)
        if action not in ("pause", "resume", "cancel", "archive", "restore"):
            raise HTTPException(404, "操作不存在")
        try:
            if action in ("archive", "restore"):
                store.set_archived(job_id, action == "archive")
            else:
                store.control(job_id, action)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return require_job(job_id)

    @app.get("/api/jobs/{job_id}/events")
    async def events(job_id: str, after: int = 0):
        require_job(job_id)
        return {"events": store.events(job_id, after)}

    @app.get("/api/jobs/{job_id}/export")
    async def export(job_id: str, format: str = "txt"):
        job = require_job(job_id)
        chunks = store.completed_text(job_id)
        incomplete = job["done"] != job["total"]
        prefix = "【部分译稿，尚未完成】\n\n" if incomplete else ""
        if format == "txt":
            content = prefix + "\n\n".join(c["translation"] for c in chunks if c["status"] in ("done", "needs_review"))
            media, extension = "text/plain", "txt"
        elif format == "bilingual":
            parts = [f"# {job['title']}", "部分译稿，尚未完成。" if incomplete else "机器译稿，请人工复核。"]
            for c in chunks:
                issues = json.loads(c["issues"])
                parts.extend([f"## 片段 {c['idx']+1}", c["source"], "### 译文", c["translation"] if c["status"] in ("done", "needs_review") else "（尚未完成；失败候选不作为译稿导出）"])
                if issues:
                    parts.append("待核对：" + "；".join(i["message"] for i in issues))
            content, media, extension = "\n\n".join(parts), "text/markdown", "md"
        elif format == "json":
            content = json.dumps({"version": __version__, "job": job, "chunks": [{**c, "issues": json.loads(c["issues"])} for c in chunks], "calls": store.calls(job_id)}, ensure_ascii=False, indent=2)
            media, extension = "application/json", "json"
        elif format == "calls":
            content = "\n".join(json.dumps(c, ensure_ascii=False) for c in store.calls(job_id)) + "\n"
            media, extension = "application/x-ndjson", "jsonl"
        else:
            raise HTTPException(422, "不支持的导出格式")
        safe_title = "".join(c for c in job["title"] if c.isalnum() or c in "-_ ")[:80] or "translation"
        name = quote(f"{safe_title}{'-partial' if incomplete else ''}.{extension}")
        return Response(content, media_type=media, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})

    @app.delete("/api/jobs/{job_id}", status_code=204)
    async def delete_job(job_id: str):
        require_job(job_id)
        try:
            store.delete(job_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(status_code=204)

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app
