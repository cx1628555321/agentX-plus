"""Real process trials. Faults affect only the loopback gateway or our own child group."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

from .common import gateway, hook, load, save
from .quality import judge, safe
from .wire import serve


@contextlib.contextmanager
def metering(folder, cfg, fault, events):
    for sub in ("bodies", "resp", "search"):
        (folder / sub).mkdir(parents=True)
    tools = cfg.get("tools", {})
    log_file = gateway.Log(folder / "requests.jsonl")
    mutex = threading.Lock()

    class Handler(gateway.Handler):
        cfg = None
        log = log_file
        prefixes = gateway.PrefixIndex()
        capture = gateway.Capture(folder / "capture")

        def proxy(self, body):
            kind, session, track, path, tool = self.route()
            match = (fault == "tool_timeout" and kind == "tool") or (
                fault == "context" and kind == "model"
            )
            with mutex:
                inject = match and not events
                if inject:
                    events.append(
                        dict(fault=fault, at=time.time(), path=path.split("?")[0])
                    )
            if not inject:
                return super().proxy(body)
            rid = uuid.uuid4().hex
            self._cap = dict(body=body, resp_status=None, resp_headers=[], resp_body=[])
            rec = dict(
                id=rid,
                request_id=rid,
                kind=kind,
                tool=tool,
                team="axplus",
                session_id=session,
                track=track,
                path=path.split("?")[0],
                model=None,
                stream=False,
                started_unix=time.time(),
                status="error",
                protocol=gateway.protocol_of(path),
                input_tokens=None,
                output_tokens=None,
                cached_tokens=None,
                finish_reason=None,
                integrity_flags=[],
                kv_flags=[],
            )
            if fault == "tool_timeout":
                time.sleep(self.cfg.fault_delay_s)
                return self.reply_error(rec, 504, "tool timeout")
            self.reply_error(rec, 400, "context_length_exceeded")

    Handler.cfg = SimpleNamespace(
        up=urlsplit(cfg["upstream"]),
        team="axplus",
        timeout=cfg.get("timeout_s", 60),
        upstream_key=os.getenv("GAAC_UPSTREAM_KEY"),
        anthropic_key=None,
        anthropic_up=None,
        include_usage=True,
        session_registry=None,
        bodies=str(folder),
        tool_ups={k: urlsplit(v) for k, v in tools.items()},
        tool_keys={
            k: os.environ["GAAC_TOOL_KEY_" + re.sub("[^A-Za-z0-9]", "_", k).upper()]
            for k in tools
            if "GAAC_TOOL_KEY_" + re.sub("[^A-Za-z0-9]", "_", k).upper() in os.environ
        },
        search_up=urlsplit(cfg["search"]) if cfg.get("search") else None,
        search_key=os.getenv("GAAC_SEARCH_KEY"),
        fault_delay_s=cfg.get("fault_delay_s", 0.1),
    )
    try:
        with serve(Handler) as url:
            yield url
    finally:
        log_file.f.close()


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    proc.wait()
    return True


def wait_for_killed_group(pgid, grace=1.0):
    # The parent has been reaped, but the OS may still be reaping killed children.
    until = time.monotonic() + grace
    while time.monotonic() < until:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)


def delivery_hashes(out, task):
    hashes = {}
    for spec in task["deliverables"]:
        p = out / safe(spec["path"])
        if (
            not p.is_file()
            or p.is_symlink()
            or not p.resolve().is_relative_to(out.resolve())
        ):
            return None
        hashes[spec["path"]] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes or None


def execute(folder, cfg, task, rep=0, fault="", issued=None):
    folder = folder.resolve()
    folder.mkdir(parents=True)
    track = task["track"]
    if track not in ("ppt", "finance", "deep-research"):
        raise ValueError(track)
    trial = "ax-" + uuid.uuid4().hex
    budget = task["time_limit_s"]
    save(folder / "task.json", task)
    out = folder / "out"
    out.mkdir()
    public = {
        k: task[k]
        for k in ("task_id", "track", "prompt", "deliverables", "time_limit_s")
    }
    public.update(
        {
            k: task[k]
            for k in ("schema", "task_set", "version", "needs_search")
            if k in task
        }
    )
    for target, source in (task.get("inputs") or {}).items():
        dest = out / safe(target)
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(source, dest)
    save(folder / "public.json", public)
    checkpoint = folder / "checkpoint.json"
    events = []
    resumed = timeout = leftover = False
    confirmed = []
    before = None
    observed = None
    signal_file = folder / "ready"
    rc = None
    with metering(folder / "gateway", cfg, fault, events) as url:
        start = time.monotonic() if issued is None else issued
        start_wall = time.time() - (time.monotonic() - start)
        deadline = start + budget
        root = f"{url}/s/{trial}/t/{track}"
        env = {k: os.environ[k] for k in ("PATH", "LANG", "TMPDIR") if k in os.environ}
        env.update(
            HOME=str(folder),
            OPENAI_BASE_URL=root + "/v1",
            OPENAI_API_KEY="gaac",
            OPENAI_MODEL=cfg["model"],
            GAAC_TRIAL_ID=trial,
            GAAC_TASK_ID=task["task_id"],
            GAAC_TRACK=track,
            GAAC_OUTPUT_DIR=str(out),
            GAAC_READY=str(signal_file),
            GAAC_TASK_PATH=str(folder / "public.json"),
            GAAC_SEARCH_URL=root + "/search",
            GAAC_TOOL_URL=root + "/tool",
            GAAC_CHECKPOINT=str(checkpoint),
            GAAC_DEADLINE=str(start_wall + budget),
            GAAC_RESUME="0",
        )
        with (folder / "process.log").open("wb") as log:
            while time.monotonic() < deadline:
                p = subprocess.Popen(
                    cfg["agent"],
                    cwd=out,
                    env=env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
                interrupted = False
                try:
                    while p.poll() is None:
                        if time.monotonic() >= deadline:
                            timeout = True
                            kill_group(p)
                            break
                        if (
                            cfg.get("delivery_signal")
                            and signal_file.is_file()
                            and not observed
                        ):
                            fingerprint = delivery_hashes(out, task)
                            if fingerprint:
                                observed = (time.monotonic(), fingerprint)
                        if fault == "interrupt" and not resumed and checkpoint.exists():
                            try:
                                confirmed = load(checkpoint)["confirmed"]
                            except (KeyError, json.JSONDecodeError):
                                confirmed = []
                            if confirmed and kill_group(p):
                                events.append(
                                    dict(
                                        fault=fault,
                                        at=time.time(),
                                        checkpoint=confirmed,
                                    )
                                )
                                interrupted = True
                                break
                        time.sleep(0.01)
                    rc = p.wait()
                finally:
                    if interrupted:
                        wait_for_killed_group(p.pid)
                    leftover = kill_group(p) or leftover
                if not interrupted:
                    break
                if cfg.get("checkpoint_verifier"):
                    before = hook(
                        cfg,
                        "checkpoint_verifier",
                        dict(phase="checkpoint", folder=str(folder), trial=trial),
                    )
                    save(folder / "checkpoint-observed.json", before)
                env["GAAC_RESUME"] = "1"
                resumed = True
        ended = time.monotonic()
        elapsed = ended - start
        verified = None
        if cfg.get("delivery_signal"):
            final = delivery_hashes(out, task)
            verified = bool(
                signal_file.is_file()
                and final
                and (not observed or observed[1] == final)
            )
            if verified and observed:
                elapsed = observed[0] - start
            save(
                folder / "delivery.json",
                dict(
                    verified=verified,
                    hashes=final,
                    first_seen=elapsed,
                    exit_s=ended - start,
                ),
            )
        timeout = timeout or ended - start > budget
    proc = dict(
        exit_code=rc,
        timed_out=timeout,
        time_limit_s=budget,
        leftover_processes=leftover,
    )
    data = dict(
        track=track,
        task=task["task_id"],
        trial=trial,
        round=rep,
        budget_s=budget,
        elapsed_s=elapsed,
        issued_unix=start_wall,
        available_unix=start_wall + elapsed,
        process=proc,
        folder=str(folder),
        fault=fault,
        injected=bool(events),
        checkpoint=confirmed,
        resumed=resumed,
        before=before,
        delivery_verified=verified,
        events=events,
    )
    save(folder / "execution.json", data)
    data.update(judge(folder, cfg, task, trial, proc))
    if elapsed > budget or verified is False:
        data["accepted"] = False
    if fault:
        review = hook(cfg, "state_verifier", data) if cfg.get("state_verifier") else {}
        save(folder / "state.json", review)
        data.update(
            writes=review.get("writes", []),
            retained=review.get("retained", []),
            state_ok=review.get("state_ok") if "writes" in review else None,
        )
        if fault == "interrupt" and "retained" not in review:
            data["state_ok"] = None
    save(folder / "trial.json", data)
    return data
