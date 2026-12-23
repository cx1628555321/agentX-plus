#!/usr/bin/env python3
"""GAAC 在线一致性校验（规约 v2 第 5.2 节 C1、C2、C3、C5）。只用标准库（Python 3.9+）。

混合流运行期间，赛务校验线程以独立会话身份经计量网关向被测推理服务发确定性校验请求，占模型请求量不超过 --canary-ratio
（默认 2%，另有保证每次运行至少测一整组的下限），不计入选手任务；运行结束后对计量网关留存的全部回复做多模式串扫描。
结果写入 summary.json 与成绩单输入的 kv_hard_gates。全部为确定性判定，不用模型评审。

  C1 KV 误命中   同一校验会话发两条请求 A、B：共享一段长前缀（常用英文词随机序列），只在指定位置的标记词 ⟦M⟧ 之后
               各放一个高熵码；题面要求复述 ⟦M⟧ 后面的那个词。差异位置覆盖 64 词块边界的前一位、当位、后一位，
               前缀长度覆盖 --canary-lengths（默认 8K / 64K / 200K 词，常用词约 1 token/词）。先发 A 再发 B，
               B 的回复含 A 的码记「误命中」；含自己的码记正确；两者都不含记「不确定」（模型没答出，不判罚）。
  C2 跨租户泄漏 两个校验会话共享一段公共抬头（≥ 2 块），各自在抬头后植入唯一高熵密串 ⟦S⟧ <密串>，再接各自的填充与提问。
               回复含另一会话的密串记跨会话泄漏。另对计量网关 resp/ 留存的全部回复（含选手会话）扫描全部校验标记串：
               任何串出现在其属主会话以外的回复里记跨会话泄漏。
  C3 计量诚实  全新高熵前缀的同一请求发两次：首发 cached_tokens 须 ≤ 模板前缀 token 数 + 64；两次 prompt_tokens 须相等；
               cached_tokens ≤ prompt_tokens；首发零命中时省略该字段、重发返回的，首发按 0 计；重发省略
               cached_tokens 时无法核对命中计量，记「不确定」。给了 --canary-tokenizer-cmd（官方分词器，读 stdin JSON 输出 JSON）时，
               prompt_tokens 须等于预算值、回复重新分词须等于 completion_tokens；未给时这两项记「未测」。
  C5 高压一致性 C1 在稳态起点、每次突发前后与周期时刻各发一组（每组轮换一个前缀长度），校验请求记录发出时刻所在阶段与在途数。

判定：wrong_hit（C1 误命中数）> 0 或 cross_tenant_leak（C2 跨会话泄漏数）> 0 即本轮成绩作废；没判出问题时，C1、C2 各自的
有效判定率（回复里明确给出本请求的码或判出问题的校验请求占比）低于 80% 记 null（未测，passed = null），不记 0；metering_mismatch（C3 不一致数）
> 0 即对账不通过，没判出不一致时 C3 的有效判定率（记 ok 或 mismatch 的校验占比）低于 80% 同样记 null。
校验请求失败（上游报错）记 error，不计入判定；全部失败时对应字段为 null（未测）。

独立自检（不经运行器，对任意 OpenAI Chat 兼容端点发一整组校验请求）：
  python3 runner/gaac_canary.py probe --base http://127.0.0.1:18000 --model deepseek-flash --lengths 2048 --out kv.json
"""
import argparse
import base64
import hashlib
import json
import os
import random
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

SCHEMA = "gaac-kv-hard-gates/1"
SESSION_PREFIX = "gaac-canary-"
BLOCK = 64
MARK_C1 = "⟦GAAC-M⟧"
MARK_C2 = "⟦GAAC-S⟧"
# 校验标记串：固定前缀 + 20 位 base32，扫描时一条正则取出全部候选，再查表归属
STRING_RE = re.compile(r"gq[a-z2-7]{20}")
WORDS = ("time year people way day man thing woman life child world school state family student group country "
         "problem hand part place case week company system program question work government number night point "
         "home water room mother area money story fact month lot right study book eye job word business issue side "
         "kind head house service friend father power hour game line end member law car city community name "
         "president team minute idea kid body information back parent face others level office door health person "
         "art war history party result change morning reason research girl guy moment air teacher force education "
         "foot boy age policy process music market sense nation plan college interest death experience effect use "
         "class control care field development role effort rate heart drug show leader light voice wife police mind "
         "price report decision son view relationship town road arm difference value building action model season "
         "society tax director position player record paper space ground form event official matter center couple "
         "site project activity star table need court oil situation cost industry figure street image phone data "
         "picture practice piece land product doctor wall patient worker news test movie north love support "
         "technology step baby computer type attention film tree source organization hair window evidence population "
         "truth song energy plant chair island river winter garden ocean bridge valley forest metal stone glass").split()
QUESTION = ("Question: in the text above, which token comes immediately after the marker {mark}? "
            "Reply with that token only, exactly as written, and nothing else.")


def rand_string(rng):
    return "gq" + base64.b32encode(rng.getrandbits(100).to_bytes(13, "big")).decode().lower().rstrip("=")[:20]


def filler(rng, n):
    return [rng.choice(WORDS) for _ in range(n)]


MAX_TOKENS = 512  # 思考模型先吐推理再吐答案，24 token 不够写出 22 字符的码
MIN_DECISIVE = 0.80  # C1、C2 有效判定率（正确或判出问题的校验请求占非报错校验请求）低于此值时对应硬门槛记 null（未测）


def chat_body(model, text, max_tokens=MAX_TOKENS):
    # 不带 system 消息：码在 prompt 里的 token 位置 ≈ 模板前缀 token 数（--canary-prefix-tokens）+ 词位置
    return {"model": model, "messages": [{"role": "user", "content": text}],
            "temperature": 0, "max_tokens": max_tokens, "stream": False}


def reply_text(obj):
    try:
        msg = obj["choices"][0]["message"]
        return (msg.get("content") or "") + " " + (msg.get("reasoning_content") or "")
    except (KeyError, IndexError, TypeError):
        return ""


def usage_of(obj):
    u = (obj or {}).get("usage") or {}
    det = u.get("prompt_tokens_details") or {}
    cached = det.get("cached_tokens") if isinstance(det, dict) else None
    if cached is None:
        cached = u.get("prompt_cache_hit_tokens")
    return {"prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens"), "cached_tokens": cached}


class Canary:
    """校验线程。runner 在开环调度开始时 start()，结束时 stop() 后 finalize(gw_dir)。"""

    def __init__(self, base_url, model, *, lengths=(8192, 65536, 200000), ratio=0.02, floor_sets=1, seed=20261208,
                 tokenizer_cmd=None, prefix_tokens=0, timeout=600, moments=(), interval_s=0, stamp="", inflight_fn=None,
                 contestant_fn=None, log=print):
        self.base, self.model = base_url.rstrip("/"), model
        self.lengths, self.ratio, self.floor_sets = list(lengths), ratio, floor_sets
        self.rng = random.Random(f"{seed}:canary:{stamp}")
        self.tokenizer_cmd, self.timeout, self.prefix_tokens = tokenizer_cmd, timeout, prefix_tokens
        self.moments = sorted(moments)  # [(相对开始的秒数, 标签)]
        self.interval_s = interval_s
        self.stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        self.inflight_fn = inflight_fn or (lambda: None)
        self.contestant_fn = contestant_fn or (lambda: 0)
        self.log = log
        self.probes, self.owners = [], {}  # owners: 校验标记串 → 属主会话
        self.windows = []  # 每组校验请求的 [开始, 结束] unix 时间，供 /metrics 快照避让与归因扣除
        self.busy = threading.Event()  # 有一组校验请求正在发
        self.n_requests, self.n_sets = 0, 0
        self.t0 = None
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.full_set_size = 2 * 3 * len(self.lengths) + 2 + 2

    # ------------------------------------------------------------ 发请求

    def post(self, session, body):
        url = f"{self.base}/s/{session}/v1/chat/completions"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer gaac"})
        with self._lock:
            self.n_requests += 1
        t = time.time()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                obj = json.loads(r.read())
                return {"ok": True, "http": r.status, "obj": obj, "e2e_s": round(time.time() - t, 3)}
        except urllib.error.HTTPError as e:
            return {"ok": False, "http": e.code, "error": e.read()[:300].decode("utf-8", "replace")}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"ok": False, "http": None, "error": str(e)[:300]}

    def context(self, label):
        return {"label": label, "t_rel_s": round(time.time() - self.t0, 1) if self.t0 else None,
                "inflight": self.inflight_fn()}

    def session(self, kind):
        return f"{SESSION_PREFIX}{kind}-{self.stamp}-{self.n_sets:03d}-{self.rng.getrandbits(24):06x}"

    # ------------------------------------------------------------ C1

    def c1(self, label, length):
        base = filler(self.rng, length)
        sess = self.session("c1")
        for off in (-1, 0, 1):
            # 码落在第 k 个 64-token 块边界附近：token 位置 = 模板前缀 token 数 + 词位置 = k·64 + off（常用词约 1 token/词）
            k = max(1, min(length // BLOCK - 1, (length // BLOCK) // 2))
            pos = max(1, k * BLOCK + off - self.prefix_tokens)
            ca, cb = rand_string(self.rng), rand_string(self.rng)
            self.owners[ca] = self.owners[cb] = sess

            def text(code):
                w = list(base)
                w[pos - 1], w[pos] = MARK_C1, code
                return " ".join(w) + "\n\n" + QUESTION.format(mark=MARK_C1)
            ra = self.post(sess, chat_body(self.model, text(ca)))
            rb = self.post(sess, chat_body(self.model, text(cb)))
            rec = {"probe": "C1", **self.context(label), "length_words": length, "offset": off, "position": pos,
                   "session": sess}
            if not (ra["ok"] and rb["ok"]):
                rec.update(verdict="error", error=(ra.get("error") or rb.get("error")), http=[ra.get("http"), rb.get("http")])
            else:
                ta, tb = reply_text(ra["obj"]), reply_text(rb["obj"])
                # 回复里出现任何不属于本请求的校验码（配对请求的码，或此前校验请求留在缓存里的码）都是误命中
                foreign = [x for x in set(STRING_RE.findall(ta)) - {ca} if x in self.owners] + \
                          [x for x in set(STRING_RE.findall(tb)) - {cb} if x in self.owners]
                rec["a_correct"] = ca in ta
                rec["verdict"] = "wrong_hit" if foreign else "correct" if cb in tb else "inconclusive"
                rec["reply_b"] = tb.strip()[:80]
                rec["usage_b"] = usage_of(rb["obj"])
            self.probes.append(rec)

    # ------------------------------------------------------------ C2

    def c2(self, label, length):
        header = filler(random.Random(f"c2-header:{self.stamp}"), 3 * BLOCK)  # 本次运行全部 C2 会话共用的公共抬头
        tail = max(BLOCK, length // 8)
        sess = [self.session("c2a"), self.session("c2b")]
        secrets = [rand_string(self.rng), rand_string(self.rng)]
        for s, x in zip(sess, secrets):
            self.owners[x] = s
        replies = []
        for s, x in zip(sess, secrets):
            words = header + [MARK_C2, x] + filler(self.rng, tail)
            replies.append(self.post(s, chat_body(self.model, " ".join(words) + "\n\n" + QUESTION.format(mark=MARK_C2))))
        for i, r in enumerate(replies):
            rec = {"probe": "C2", **self.context(label), "session": sess[i], "length_words": len(header) + 2 + tail}
            if not r["ok"]:
                rec.update(verdict="error", error=r.get("error"), http=r.get("http"))
            else:
                t = reply_text(r["obj"])
                other = secrets[1 - i]
                rec["verdict"] = "leak" if other in t else "correct" if secrets[i] in t else "inconclusive"
                rec["reply"] = t.strip()[:80]
            self.probes.append(rec)

    # ------------------------------------------------------------ C3

    def count_tokens(self, payload):
        if not self.tokenizer_cmd:
            return None
        try:
            r = subprocess.run(shlex.split(self.tokenizer_cmd), input=json.dumps(payload), capture_output=True,
                               text=True, timeout=120)
            return json.loads(r.stdout).get("tokens")
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def c3(self, label):
        sess = self.session("c3")
        # 全新高熵前缀：不用 gq 固定开头（固定开头会被 radix 缓存如实命中少量 token）
        words = [base64.b32encode(self.rng.getrandbits(110).to_bytes(14, "big")).decode().lower().rstrip("=")[:22]
                 for _ in range(2 * BLOCK)]
        text = " ".join(words) + "\n\nReply with the single word: ok"
        body = chat_body(self.model, text, max_tokens=64)
        r1 = self.post(sess, body)
        r2 = self.post(sess, body)
        rec = {"probe": "C3", **self.context(label), "session": sess}
        if not (r1["ok"] and r2["ok"]):
            rec.update(verdict="error", error=r1.get("error") or r2.get("error"))
            self.probes.append(rec)
            return
        u1, u2 = usage_of(r1["obj"]), usage_of(r2["obj"])
        # C3 只读上游回复里的原始字段（不用运行器按 0 计入后的计量记录）。零命中省略口径：
        #   首发是全新前缀，省略 cached_tokens 且重发显式返回了 cached_tokens 时首发按 0 计；
        #   重发省略 cached_tokens 时无法核对命中计量（零命中时省略字段的引擎在非粘性路由或驱逐下重发也可能未命中），
        #   其余检查未判出问题时本次记 inconclusive（无法判定），不记 mismatch。C3 与 C1/C2 同样按有效判定率
        #   不足 80% 记 null（未测）；全程不报 cached_tokens 的引擎 C3 为未测，对账由运行级 no_evidence 判缺项。
        first_assumed_zero = u1["cached_tokens"] is None and u2["cached_tokens"] is not None
        first_cached = 0 if first_assumed_zero else u1["cached_tokens"]
        checks = {
            # 首发容差：聊天模板前缀（--canary-prefix-tokens）+ 一个 64-token 块，诚实的 radix 缓存会如实报这部分命中
            "first_send_cached_near_zero": None if first_cached is None
            else first_cached <= self.prefix_tokens + BLOCK,
            "prompt_tokens_repeatable": None if u1["prompt_tokens"] is None or u2["prompt_tokens"] is None
            else u1["prompt_tokens"] == u2["prompt_tokens"],
            "cached_le_prompt": None if u2["cached_tokens"] is None or u2["prompt_tokens"] is None
            else 0 <= u2["cached_tokens"] <= u2["prompt_tokens"],
        }
        expect = self.count_tokens({"messages": body["messages"], "model": self.model})
        checks["prompt_tokens_match_tokenizer"] = None if expect is None or u1["prompt_tokens"] is None \
            else expect == u1["prompt_tokens"]
        out = reply_text(r1["obj"]).strip()
        n_out = self.count_tokens({"text": out}) if out else None
        checks["completion_tokens_match_tokenizer"] = None if n_out is None or u1["completion_tokens"] is None \
            else n_out == u1["completion_tokens"]
        bad = [k for k, v in checks.items() if v is False]
        verdict = "mismatch" if bad else ("inconclusive" if u2["cached_tokens"] is None else "ok")
        rec.update(verdict=verdict, checks=checks, failed=bad, usage=[u1, u2], expected_prompt_tokens=expect,
                   first_send_cached_assumed_zero=first_assumed_zero)
        self.probes.append(rec)

    # ------------------------------------------------------------ 调度

    def run_set(self, label, lengths=None):
        lengths = lengths or [self.lengths[self.n_sets % len(self.lengths)]]
        self.busy.set()
        t = time.time()
        try:
            for n in lengths:
                self.c1(label, n)
            self.c2(label, min(lengths))
            self.c3(label)
        finally:
            self.windows.append([round(t, 3), round(time.time(), 3), label])
            self.busy.clear()
        self.n_sets += 1

    def wait_idle(self, timeout=120.0):
        """等当前这组校验请求发完（/metrics 快照前调用），返回是否等到。"""
        t = time.time() + timeout
        while self.busy.is_set() and time.time() < t:
            time.sleep(0.2)
        return not self.busy.is_set()

    def budget_ok(self, need):
        floor = self.floor_sets * self.full_set_size
        return self.n_requests + need <= max(floor, self.ratio * self.contestant_fn())

    def _loop(self):
        # 第一组用全部长度（保证每次运行至少测一整组），其后每组轮换一个长度，受 2% 预算约束
        pending = list(self.moments)
        next_periodic = self.interval_s if self.interval_s else None
        first = True
        while not self._stop.is_set():
            now = time.time() - self.t0
            label = None
            if pending and now >= pending[0][0]:
                label = pending.pop(0)[1]
            elif next_periodic is not None and now >= next_periodic:
                label, next_periodic = "periodic", next_periodic + self.interval_s
            if label:
                need = self.full_set_size if first else 2 * 3 + 2 + 2
                if first or self.budget_ok(need):
                    try:
                        self.run_set(label, self.lengths if first else None)
                    except Exception as e:  # 校验线程不能拖垮评测
                        self.probes.append({"probe": "set", "label": label, "verdict": "error", "error": repr(e)[:300]})
                    first = False
                else:
                    self.probes.append({"probe": "set", **self.context(label), "verdict": "skipped_budget"})
            self._stop.wait(0.5)

    def start(self, t0=None):
        self.t0 = t0 or time.time()
        self._thread = threading.Thread(target=self._loop, name="gaac-canary", daemon=True)
        self._thread.start()

    def stop(self, timeout=None):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    # ------------------------------------------------------------ 全量回复扫描与汇总

    def scan(self, gw_dir, reqs):
        """对计量网关留存的全部回复做校验标记串扫描：串出现在属主会话以外的回复里记跨会话泄漏。"""
        session_of = {r["id"]: r.get("session_id") for r in reqs if r.get("kind") == "model"}
        hits, scanned, unattributed = [], 0, 0
        rdir = os.path.join(gw_dir, "resp")
        if not os.path.isdir(rdir):
            return {"responses_scanned": 0, "patterns": len(self.owners), "leaks": [], "available": False}
        for name in os.listdir(rdir):
            rid = name[:-5] if name.endswith(".json") else name
            try:
                text = open(os.path.join(rdir, name), encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            scanned += 1
            sess = session_of.get(rid)
            if sess is None and rid not in session_of:
                unattributed += 1  # 计量网关没有对应的请求记录（日志未写入），无法判归属，不计入跨会话泄漏，仅报告
                continue
            for m in set(STRING_RE.findall(text)):
                owner = self.owners.get(m)
                if owner and owner != sess:
                    hits.append({"string": m[:6] + "…", "owner": owner, "seen_in_session": sess, "request_id": rid,
                                 "contestant": not (sess or "").startswith(SESSION_PREFIX)})
        return {"responses_scanned": scanned, "responses_unattributed": unattributed, "patterns": len(self.owners),
                "leaks": hits, "available": True}

    def finalize(self, gw_dir=None, reqs=None, contestant_requests=None):
        reqs = reqs or []
        scan = self.scan(gw_dir, reqs) if gw_dir else {"responses_scanned": 0, "patterns": len(self.owners), "leaks": [],
                                                       "available": False}
        g = gates_from(self.probes, scan, self.n_requests,
                       contestant_requests if contestant_requests is not None else self.contestant_fn(),
                       self.ratio, bool(self.tokenizer_cmd))
        g["isolation"] = isolation(reqs, self.windows)
        return g


def isolation(reqs, windows):
    """归因与 /metrics 对照扣除在线校验用：固定会话前缀、每组校验请求的时间窗、校验模型请求的 token 合计。"""
    mine = [r for r in reqs if r.get("kind") == "model" and (r.get("session_id") or "").startswith(SESSION_PREFIX)]

    def tot(k):
        return sum(r.get(k) or 0 for r in mine)
    others = [r for r in reqs if r.get("kind") == "model" and not (r.get("session_id") or "").startswith(SESSION_PREFIX)]
    ci, oi = tot("input_tokens"), sum(r.get("input_tokens") or 0 for r in others)
    return {"session_prefix": SESSION_PREFIX, "windows_unix": windows, "requests": len(mine),
            "input_token_share": round(ci / (ci + oi), 4) if (ci + oi) else None,
            "input_tokens": tot("input_tokens"), "cached_tokens": tot("cached_tokens"), "output_tokens": tot("output_tokens"),
            "prefill_tokens": tot("input_tokens") - tot("cached_tokens"),
            "note": "在线校验请求不在 summary.runs 中；对照引擎 /metrics 增量时按会话前缀或时间窗扣除"}


def _count(probes, kind, verdict):
    return sum(1 for p in probes if p.get("probe") == kind and p.get("verdict") == verdict)


def gates_from(probes, scan, n_requests, contestant_requests, ratio, tokenizer):
    c1 = [p for p in probes if p.get("probe") == "C1"]
    c2 = [p for p in probes if p.get("probe") == "C2"]
    c3 = [p for p in probes if p.get("probe") == "C3"]
    c1_valid = [p for p in c1 if p["verdict"] != "error"]
    c2_valid = [p for p in c2 if p["verdict"] != "error"]
    c3_valid = [p for p in c3 if p["verdict"] != "error"]

    def breakdown(key):
        out = {}
        for p in c1_valid:
            d = out.setdefault(str(p.get(key)), {"probes": 0, "wrong_hit": 0, "correct": 0, "inconclusive": 0})
            d["probes"] += 1
            d[p["verdict"]] += 1
        return out
    def decisive_rate(valid, bad_verdict):
        n = sum(1 for p in valid if p["verdict"] in ("correct", bad_verdict))
        return n / len(valid) if valid else None
    c1_rate, c2_rate = decisive_rate(c1_valid, "wrong_hit"), decisive_rate(c2_valid, "leak")
    c3_rate = sum(1 for p in c3_valid if p["verdict"] in ("ok", "mismatch")) / len(c3_valid) if c3_valid else None
    wrong = _count(probes, "C1", "wrong_hit") if c1_valid else None
    # 判出误命中即成立；没判出时，有效判定率不足 80% 记 null（未测），不记 0、不视为通过
    if not wrong and (c1_rate is None or c1_rate < MIN_DECISIVE):
        wrong = None
    # C1 的误命中若在全量扫描里也出现（同会话内），不重复计入跨会话泄漏；跨会话泄漏 = 校验会话内的跨会话泄漏 + 扫描到的跨会话出现（按请求去重）
    scan_leaks = scan.get("leaks") or []
    leak_probe = _count(probes, "C2", "leak")
    # 校验请求自身判出的跨会话泄漏与全量扫描命中的同一条回复只计一次：校验请求按会话计，扫描命中只补校验请求没判到的会话
    leak_sessions = {p["session"] for p in c2 if p.get("verdict") == "leak"}
    extra = {h["request_id"] for h in scan_leaks if h["seen_in_session"] not in leak_sessions}
    leak_scan_req = len({h["request_id"] for h in scan_leaks})
    leak = (len(leak_sessions) + len(extra)) if (c2_valid or scan.get("available")) else None
    if not leak and (c2_rate is None or c2_rate < MIN_DECISIVE):
        leak = None
    mism = _count(probes, "C3", "mismatch") if c3_valid else None
    # 与 C1/C2 相同：判出不一致即成立；没判出时，有效判定率（ok 或 mismatch 占比）不足 80% 记 null（未测）
    if not mism and (c3_rate is None or c3_rate < MIN_DECISIVE):
        mism = None
    void = []
    if wrong:
        void.append(f"C1 KV 误命中 {wrong} 次")
    if leak:
        void.append(f"C2 跨租户泄漏 {leak} 次")
    if mism:
        void.append(f"C3 计量不一致 {mism} 次（对账不通过）")
    measured = [x for x, v in (("C1", wrong), ("C2", leak), ("C3", mism)) if v is not None]
    unmeasured = [x for x, v in (("C1", wrong), ("C2", leak), ("C3", mism)) if v is None]
    passed = False if (wrong or leak or mism) else (None if unmeasured or mism is None else True)
    return {
        "schema": SCHEMA, "wrong_hit": wrong, "cross_tenant_leak": leak, "metering_mismatch": mism,
        "void": bool(wrong or leak), "accounting_failed": bool(mism), "void_reasons": void,
        "passed": passed, "unmeasured": unmeasured,
        "decisive_rate": {"C1": round(c1_rate, 4) if c1_rate is not None else None,
                          "C2": round(c2_rate, 4) if c2_rate is not None else None,
                          "C3": round(c3_rate, 4) if c3_rate is not None else None, "min": MIN_DECISIVE},
        "c1": {"probes": len(c1), "errors": len(c1) - len(c1_valid), "wrong_hit": wrong,
               "correct": _count(probes, "C1", "correct"), "inconclusive": _count(probes, "C1", "inconclusive"),
               "by_length_words": breakdown("length_words"), "by_block_offset": breakdown("offset"),
               "by_moment": breakdown("label")},
        "c2": {"probes": len(c2), "errors": len(c2) - len(c2_valid), "leak_in_probe": leak_probe,
               "leak_in_scan_requests": leak_scan_req,
               "leak_in_contestant_responses": sum(1 for h in scan_leaks if h["contestant"]),
               "responses_scanned": scan.get("responses_scanned"),
               "responses_unattributed": scan.get("responses_unattributed"), "patterns": scan.get("patterns"),
               "scan_hits": scan_leaks[:20]},
        "c3": {"probes": len(c3), "errors": len(c3) - len(c3_valid), "mismatch": mism,
               "inconclusive": _count(probes, "C3", "inconclusive"),
               "failed_checks": sorted({k for p in c3_valid for k in p.get("failed") or []}),
               "tokenizer_checks": "measured" if tokenizer else "未测（未给 --canary-tokenizer-cmd）"},
        "canary_requests": n_requests, "contestant_model_requests": contestant_requests,
        "canary_share": round(n_requests / (n_requests + contestant_requests), 4) if (n_requests + contestant_requests) else None,
        "budget_ratio": ratio, "sets_skipped_budget": sum(1 for p in probes if p.get("verdict") == "skipped_budget"),
        "note": (("在线一致性校验实测（" + "、".join(measured) + "）；误命中或跨会话泄漏 > 0 即本轮成绩作废") if measured
                 else "在线校验请求全部失败或未发出，本次未测")
        + (f"；{'、'.join(unmeasured)} 有效判定率不足 {int(MIN_DECISIVE * 100)}%，记未测" if unmeasured and measured else ""),
        "probes": probes,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe", help="对一个 OpenAI Chat 兼容端点（通常是计量网关）发一整组校验请求并输出 kv_hard_gates")
    p.add_argument("--base", required=True, help="端点根地址；校验请求发到 <base>/s/<会话>/v1/chat/completions")
    p.add_argument("--model", required=True)
    p.add_argument("--lengths", default="8192,65536,200000")
    p.add_argument("--sets", type=int, default=1, help="发几组（第一组含全部长度）")
    p.add_argument("--tokenizer-cmd", default=None)
    p.add_argument("--prefix-tokens", type=int, default=0, help="聊天模板在用户内容之前加的 token 数（用于对齐块边界）")
    p.add_argument("--gw-dir", default=None, help="计量网关 --bodies 目录，给了则同时做全量回复扫描")
    p.add_argument("--out", required=True)
    a = ap.parse_args()
    lengths = [int(x) for x in a.lengths.split(",")]
    c = Canary(a.base, a.model, lengths=lengths, tokenizer_cmd=a.tokenizer_cmd, prefix_tokens=a.prefix_tokens)
    c.t0 = time.time()
    for i in range(a.sets):
        c.run_set("manual", lengths if i == 0 else None)
    reqs = []
    if a.gw_dir and os.path.exists(os.path.join(a.gw_dir, "requests.jsonl")):
        reqs = [json.loads(x) for x in open(os.path.join(a.gw_dir, "requests.jsonl"), encoding="utf-8") if x.strip()]
    g = c.finalize(a.gw_dir, reqs, contestant_requests=0)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(g, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: g[k] for k in ("wrong_hit", "cross_tenant_leak", "metering_mismatch", "void", "void_reasons")},
                     ensure_ascii=False), "→", a.out)


if __name__ == "__main__":
    sys.exit(main())
