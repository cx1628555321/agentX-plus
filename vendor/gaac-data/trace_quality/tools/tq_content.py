#!/usr/bin/env python3
"""Content features of relay-recorded sessions -> numbers and hashes only.

Reads a tar stream (stdin or a file) of raw run directories as they sit under $GAAC_BENCH
(e.g. ``harness/traces/raw/<trial>/relay/...``, ``traces/raw/pptx/pp01/relay/...``) and writes one
JSON line per run directory:

    {"key": "<path of the run dir relative to $GAAC_BENCH>",
     "requests": [{"id", "ts", "status", "agent", "inp", "out", "cached", "n_msgs",
                   "res": [[content_hash, err, err_class, chars], ...],   # tool results new in this request
                   "calls": [[name, kind, sig, writes], ...],             # assistant tool calls new in this request
                   "resp_calls": [...], "resp_chars": int|null}],          # the response, when resp/<id>.json exists
     "urls": [url_hash, ...]}                                              # every URL seen in tool results / call args

The assistant message and tool results that answer request k appear for the first time in the body of
request k+1; ``tq_session`` shifts them back. Text is read only inside this process to compute hashes and
the fixed error / URL patterns; nothing textual is written.

usage: zstd -dc --long=27 raw.tar.zst | python3 tq_content.py - --out content.jsonl
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tarfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'workload', 'tools'))
import gaac_workload as gw  # noqa: E402

# ------------------------------------------------------------------ patterns (fixed, versioned)

EXIT_CODE = re.compile(r'(?:exit code|exit status|exited with code|returncode)[:= ]+(-?\d+)', re.I)
ERR_HEAD = re.compile(r'^\s*(?:error\b|err:|fatal\b|traceback \(most recent call last\)|exception\b|\{"error"|'
                      r'tool error|failed to\b|command failed|permission denied)', re.I)
# environment / infrastructure failures (not the agent's own mistake)
ENV_ERR = re.compile(
    r'(connection (?:refused|reset|aborted)|econnrefused|econnreset|timed? ?out\b|timeout(?:error)?\b|'
    r'temporary failure in name resolution|name or service not known|network is unreachable|'
    r'\b(?:502|503|504) (?:bad gateway|service unavailable|gateway time-?out)|bad gateway|service unavailable|'
    r'rate limit|too many requests|\b429\b|quota exceeded|insufficient (?:balance|quota)|\b402\b|'
    r'sandbox (?:denied|violation)|denied by (?:sandbox|policy)|operation not permitted|ssrf|'
    r'no space left on device|out of memory|killed\b|cannot allocate memory|'
    r'mcp (?:server )?(?:error|unavailable|disconnected)|tool .{0,40}not available)', re.I)
URL = re.compile(r'https?://[^\s\'"<>\)\]\}`|,]+', re.I)
WRITE_HINT = re.compile(r'(>\s*[\w./-]|cat\s*>|tee\s|\.save\(|to_excel|to_csv|write_text|open\([^)]*[\'"]w|'
                        r'apply_patch|mkdir|cp\s|mv\s|sed\s+-i|\bpatch\b)')
WRITE_TOOLS = {'write', 'write_file', 'edit', 'edit_file', 'apply_patch', 'str_replace', 'create_file',
               'render_pptx', 'send_file', 'save_file'}


def h16(s):
    return hashlib.sha1(s.encode('utf-8', 'surrogatepass')).hexdigest()[:16]


def norm_url(u):
    u = u.rstrip('.;:')
    u = re.sub(r'^https?://', '', u, flags=re.I)
    u = re.sub(r'^www\.', '', u, flags=re.I)
    u = u.split('#')[0]
    host, _, path = u.partition('/')
    path = path.split('?')[0].rstrip('/')
    return host.lower() + ('/' + path if path else '')


def url_hashes(text):
    return {h16(norm_url(u)) for u in URL.findall(text or '')}


def text_of(content):
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                v = c.get('text') if c.get('text') is not None else c.get('content')
                parts.append(v if isinstance(v, str) else text_of(v) if isinstance(v, list)
                             else json.dumps(c, ensure_ascii=False, sort_keys=True))
            else:
                parts.append(str(c))
        return '\n'.join(parts)
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def classify_result(text, ok=None):
    """-> (err, err_class) ; err_class in {None, 'env', 'task'}"""
    t = text or ''
    head = t[:400]
    tail = t[-400:]
    err = False
    m = EXIT_CODE.findall(tail) or EXIT_CODE.findall(head)
    if m:
        err = int(m[-1]) != 0
    elif ERR_HEAD.search(head):
        err = True
    if ok is False:
        err = True
    if not err:
        return False, None
    return True, ('env' if ENV_ERR.search(head + '\n' + tail) else 'task')


def _fold(v):
    if isinstance(v, str):
        return re.sub(r'\s+', ' ', v).strip()
    if isinstance(v, dict):
        return {k: _fold(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_fold(x) for x in v]
    return v


def norm_args(a):
    """Canonical argument text for call signatures: JSON key order and formatting whitespace are ignored, and
    whitespace runs inside string values are folded (rules >= 0.3)."""
    if isinstance(a, str):
        try:
            a = json.loads(a, strict=False)
        except ValueError:
            return re.sub(r'\s+', ' ', a).strip()
    return json.dumps(_fold(a), ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def call_feat(name, args):
    na = norm_args(args)
    n = (name or '').lower()
    writes = n in WRITE_TOOLS or (gw.tool_kind(name, na) in ('shell', 'compile_test') and bool(WRITE_HINT.search(na)))
    return [name or '', gw.tool_kind(name, na), h16((name or '') + '\x00' + na), bool(writes)], url_hashes(na)


def msg_key(m):
    return h16(json.dumps({'r': m.get('role'), 'c': m.get('content'), 't': m.get('tool_calls'),
                           'i': m.get('tool_call_id')}, ensure_ascii=False, sort_keys=True))


def msg_feat(m, urls, callmap):
    """URLs count as 'retrieved' only from results of non-file, non-write calls (and from fetch-style call
    arguments), so a report that is written and read back cannot ground its own citations."""
    role = m.get('role')
    if role == 'tool' or (role == 'user' and isinstance(m.get('content'), list)
                          and any(isinstance(c, dict) and c.get('type') == 'tool_result' for c in m['content'])):
        t = text_of(m.get('content'))
        cid = m.get('tool_call_id')
        if cid is None and isinstance(m.get('content'), list):
            cid = next((c.get('tool_use_id') for c in m['content'] if isinstance(c, dict) and c.get('tool_use_id')), None)
        kind, writes = callmap.get(cid, ('other', False))
        if kind not in ('file',) and not writes:
            urls |= url_hashes(t)
        ok = None
        if isinstance(m.get('content'), list):
            ok = not any(isinstance(c, dict) and c.get('is_error') for c in m['content'])
        err, cls = classify_result(t, ok)
        return ('res', [h16(t), err, cls, len(t)])
    if role == 'assistant':
        calls = []
        tcs = [(tc.get('id'), (tc.get('function') or tc).get('name'),
                (tc.get('function') or tc).get('arguments', (tc.get('function') or tc).get('input')))
               for tc in (m.get('tool_calls') or [])]
        if isinstance(m.get('content'), list):  # anthropic style tool_use blocks
            tcs += [(c.get('id'), c.get('name'), c.get('input')) for c in m['content']
                    if isinstance(c, dict) and c.get('type') == 'tool_use']
        for cid, name, args in tcs:
            f, u = call_feat(name, args)
            if not f[3] and f[1] != 'file':
                urls |= u
            callmap[cid] = (f[1], f[3])
            calls.append(f)
        return ('asst', calls)
    return (role or 'other', None)


# ------------------------------------------------------------------ tar walking

def split_member(name):
    """'harness/traces/raw/T/relay/bodies/x.json' -> ('harness/traces/raw/T', 'bodies', 'x.json')"""
    parts = name.lstrip('./').split('/')
    for i, p in enumerate(parts):
        if p.startswith('relay') and i > 0 and (i + 1 < len(parts) or p.endswith('.jsonl')):
            if p.endswith('.jsonl'):
                return '/'.join(parts[:i]), 'log', p
            rest = parts[i + 1:]
            if len(rest) == 1 and rest[0].endswith('.jsonl'):
                return '/'.join(parts[:i]), 'log', rest[0]
            if len(rest) == 2 and rest[0] in ('bodies', 'resp'):
                return '/'.join(parts[:i]), rest[0], rest[1]
    return None, None, None


class Run:
    def __init__(self, key):
        self.key = key
        self.rows = []
        self.bodies = {}     # id -> [msg_key...]
        self.feats = {}      # msg_key -> feature
        self.resp = {}       # id -> (calls, chars)
        self.urls = set()
        self.callmap = {}

    def add(self, kind, fname, data):
        if kind == 'log':
            for line in data.splitlines():
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if 'prompt_tokens' in j or 'msg_hashes' in j or 'n_msgs' in j:
                    self.rows.append(j)
            return
        try:
            j = json.loads(data)
        except ValueError:
            return
        rid = fname.rsplit('.', 1)[0]
        if kind == 'bodies':
            msgs = j.get('messages') or []
            if j.get('system') and not any(m.get('role') == 'system' for m in msgs):
                msgs = [{'role': 'system', 'content': j['system']}] + msgs
            keys = []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                k = msg_key(m)
                if k not in self.feats:
                    self.feats[k] = msg_feat(m, self.urls, self.callmap)
                keys.append(k)
            self.bodies[rid] = keys
        elif kind == 'resp':
            calls = []
            for tc in j.get('tool_calls') or []:
                fn = tc.get('function') or tc
                f, u = call_feat(fn.get('name'), fn.get('arguments'))
                if not f[3] and f[1] != 'file':
                    self.urls |= u
                calls.append(f)
            self.resp[rid] = (calls, len(text_of(j.get('content'))))

    def finish(self):
        rows = sorted(self.rows, key=lambda r: r.get('ts') or 0)
        seen = set()
        out = []
        for r in rows:
            path = r.get('path') or ''
            if path and not re.search(r'(chat/completions|/messages|/responses)', path):
                continue
            agent = r.get('agent_id') or 'main'
            sess = r.get('session') or ''
            m = re.search(r'x-agent-id=([^&;\s]+)', sess)
            if m:
                agent = m.group(1)
            keys = self.bodies.get(r.get('id'), [])
            res, calls = [], []
            for k in keys:
                if k in seen:
                    continue
                seen.add(k)
                kind, f = self.feats.get(k, ('other', None))
                if kind == 'res':
                    res.append(f)
                elif kind == 'asst' and f:
                    calls.extend(f)
            rc, rch = self.resp.get(r.get('id'), (None, None))
            out.append({'id': r.get('id'), 'ts': r.get('ts'), 'status': r.get('status'), 'agent': agent,
                        'inp': r.get('prompt_tokens'), 'out': r.get('completion_tokens'),
                        'cached': r.get('cached_tokens'), 'finish': r.get('finish_reason'),
                        'n_msgs': r.get('n_msgs') if r.get('n_msgs') is not None else len(keys),
                        'has_body': bool(keys), 'res': res, 'calls': calls,
                        'resp_calls': rc, 'resp_chars': rch})
        return {'key': self.key, 'requests': out, 'urls': sorted(self.urls)}


def walk(stream, out, keep=None):
    tf = tarfile.open(fileobj=stream, mode='r|*')
    cur = None
    n = 0
    for mem in tf:
        if not mem.isfile():
            continue
        key, kind, fname = split_member(mem.name)
        if key is None:
            continue
        if keep and key not in keep:
            continue
        if cur is None or cur.key != key:
            if cur is not None:
                out.write(json.dumps(cur.finish(), separators=(',', ':')) + '\n')
                n += 1
            cur = Run(key)
        f = tf.extractfile(mem)
        cur.add(kind, fname, f.read().decode('utf-8', 'replace'))
    if cur is not None:
        out.write(json.dumps(cur.finish(), separators=(',', ':')) + '\n')
        n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('tar', help="tar file or '-' for stdin")
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    src = sys.stdin.buffer if a.tar == '-' else open(a.tar, 'rb')
    with open(a.out, 'w') as o:
        n = walk(src, o)
    print(f'{n} run dirs -> {a.out}', file=sys.stderr)


if __name__ == '__main__':
    main()
