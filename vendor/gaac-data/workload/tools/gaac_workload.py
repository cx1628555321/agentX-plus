#!/usr/bin/env python3
"""Shared loader for GAAC agent traces (numbers only).

Reads three kinds of sources on the GAAC Agent host and turns every session into a
uniform list of requests:

* recorded sessions  $GAAC_BENCH/shared/sessions/<set>/<id>/{meta.json,steps.jsonl}
  plus the relay log under meta.raw_dir (HTTP status, reasoning tokens, failed calls)
* Harbor official runs  $GAAC_BENCH/harness/traces/{agents_index.json,agentx,sidecars,raw}
* converted third-party sessions  $GAAC_BENCH/shared/sessions/<set>/<id>/{meta.json,weka.json}

Nothing in here reads prompt, reply or tool *content* into the outputs. Tool-call
arguments are only matched against a fixed regex to label a call as compile/test;
the argument text itself is dropped right away.
"""
import glob
import json
import os
import re
from collections import Counter

BLOCK = 64

# ---------------------------------------------------------------- labels

TASK_BY_SET = {
    'own_pptx': 'PPT', 'v1_pptx': 'PPT',
    'own_dr': '深度调研', 'v1_deep_research': '深度调研', 'octos_256k': '深度调研(256K压缩)',
    'own_fa': '财报', 'fin_v2': '财报(XLSX)', 'v1_financial_xlsx': '财报(XLSX)',
    'v1_coding': '编程', 'v1_data_analysis': '数据分析', 'v1_multiturn': '多轮对话',
    'v1_long_document': '长文档', 'v1_subagent': '子agent混合',
    'agentx_full': '真实开发(Claude Code)', 'tcommons_full': '真实开发(Claude Code)',
    'tracelab_full': '真实开发(CLI agent)',
    'drtraj1000': '深度调研(SFT转换)', 'lite': '深度调研(SFT转换)', 's1_dr': '深度调研(SFT转换)',
    's1_file': '文件/代码(SFT转换)',
}
HARNESS_TASK = {'ssb': 'SSB(SpreadsheetBench)', 'tb21': 'TB2.1(Terminal-Bench)', 'dacode': 'DA-Code'}

# Sets that duplicate another set (256k truncations / subsets) are skipped.
DEFAULT_SETS = ['own_pptx', 'own_dr', 'own_fa', 'fin_v2', 'octos_256k', 'subagent',
                'v1_coding', 'v1_data_analysis', 'v1_deep_research', 'v1_financial_xlsx',
                'v1_long_document', 'v1_multiturn', 'v1_pptx', 'v1_subagent',
                'agentx_full', 'tracelab_full', 'tcommons_full', 'lmcache',
                'drtraj1000', 'lite', 's1_dr', 's1_file']

# Public upstream benchmarks / public third-party traces: allowed as dataset sources.
PUBLIC_SETS = {'agentx_full', 'tracelab_full', 'tcommons_full', 'lmcache', 'drtraj1000',
               'lite', 's1_dr', 's1_file', 'harness'}


def agent_label(meta, model):
    fw = (meta.get('agent_framework') or '').lower()
    ds = meta.get('dataset', '')
    if fw.startswith('octos'):
        return 'Octos'
    if fw.startswith('pi '):
        return 'pi'
    if fw.startswith('gaac_swarm'):
        return 'gaac_swarm(lead+子agent)'
    if ds == 'lmcache':
        sid = meta.get('session_id', '')
        if 'swe' in sid.lower():
            return 'OpenHands'
        if 'gaia' in sid.lower():
            return 'Inspect'
        return 'OpenClaw类(WildClaw)'
    if ds in ('agentx_full', 'tcommons_full'):
        return 'Claude Code'
    if ds == 'tracelab_full':
        return 'Codex CLI' if re.search(r'gpt|codex', model or '') else 'Claude Code'
    if ds.startswith('drtraj'):
        return 'OpenResearcher(SFT)'
    if ds == 'lite':
        return 'LiteResearcher(SFT)'
    if ds.startswith('s1'):
        return 'S1-DeepResearch(SFT)'
    return meta.get('agent_framework') or ds


def task_label(meta):
    ds = meta.get('dataset', '')
    if ds == 'subagent':
        t = meta.get('task_id', '')
        return '深度调研' if t.startswith('sdr') else '财报(XLSX)' if t.startswith('sfa') else '子agent混合'
    if ds == 'lmcache':
        sid = meta.get('session_id', '').lower()
        return 'SWE-bench' if 'swe' in sid else 'GAIA' if 'gaia' in sid else 'WildClaw'
    return TASK_BY_SET.get(ds, ds)


def model_family(m):
    if not m:
        return 'unknown'
    m = m.replace('kimi/', 'kimi-')
    m = re.sub(r'-\d{8}$', '', m)
    return {'deepseek-flash': 'deepseek-v4.1-flash', 'deepseek-v4.1-flash': 'deepseek-v4.1-flash'}.get(m, m)


COMPILE_TEST = re.compile(
    r'\b(make|cmake|ninja|gcc|g\+\+|clang|rustc|cargo\s+(build|test|check|run)|go\s+(build|test|vet)|javac|mvn|gradle|'
    r'tsc|npm\s+(run\s+)?(build|test)|yarn\s+(build|test)|pnpm\s+(build|test)|pytest|py\.test|unittest|tox|nosetests|'
    r'ctest|jest|vitest|mocha|dotnet\s+(build|test)|ghc|stack\s+(build|test)|coqc|lean|lake\s+build|verilator|iverilog)\b')


def tool_kind(name, args):
    """Coarse label of one tool call. Argument text is not kept."""
    n = (name or '').lower()
    a = args or ''
    if n in ('exec_command', 'bash', 'shell', 'run_shell', 'execute', 'terminal', 'run_command', 'exec'):
        return 'compile_test' if COMPILE_TEST.search(a) else 'shell'
    if 'search' in n or 'fetch' in n or 'read_url' in n or 'web' in n:
        return 'web'
    if 'spawn' in n or 'subagent' in n or 'delegate' in n or n == 'task':
        return 'spawn'
    if n in ('read', 'read_file', 'write', 'write_file', 'edit', 'edit_file', 'apply_patch', 'str_replace', 'glob', 'grep', 'ls'):
        return 'file'
    return 'other'


# ---------------------------------------------------------------- request record
# keys: agent, t, api, think, inp, out, reasoning, cached, hids, tools(list kinds), finish, status, model

def _lcp(a, b):
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


# Only model-call paths count as requests / failures. The relay also proxies other endpoints (/mcp tool
# traffic, /props probes, /v1/models ...) whose non-200 answers are not failed model calls.
CHAT_PATH = re.compile(r'/(chat/completions|completions|messages|responses)/?(\?.*)?$')


def is_model_call(path):
    return path is None or bool(CHAT_PATH.search(path))


def ok_status(status):
    return status is not None and 200 <= int(status) < 300


def failed_status(status):
    return status is not None and not ok_status(status)


def _relay_rows(raw_dir, home):
    if not raw_dir:
        return []
    d = raw_dir.replace('~', home, 1)
    rows = []
    for p in sorted(glob.glob(os.path.join(d, '**', 'relay*.jsonl'), recursive=True)):
        try:
            for line in open(p):
                line = line.strip()
                if not line:
                    continue
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if 'status' not in j and 'prompt_tokens' not in j:
                    continue
                if not is_model_call(j.get('path')):
                    continue
                rows.append({'status': j.get('status'), 'path': j.get('path'), 'inp': j.get('prompt_tokens'), 'out': j.get('completion_tokens'),
                             'reasoning': j.get('reasoning_tokens'), 'e2e_ms': j.get('e2e_ms'), 'ttft_ms': j.get('ttft_ms'),
                             'finish': j.get('finish_reason'), 'ts': j.get('ts'), 'cached': j.get('cached_tokens'),
                             'err': (j.get('error') or j.get('error_type') or '')[:60] if isinstance(j.get('error') or j.get('error_type'), str) else ''})
        except OSError:
            continue
    rows.sort(key=lambda r: r['ts'] or 0)
    return rows


def _flatten_weka(w):
    out = []

    def add(reqs, agent):
        for r in reqs:
            if r.get('type') == 'subagent':
                add(r.get('requests', []), r.get('agent_id') or 'sub')
                continue
            out.append({'agent': agent, 't': float(r.get('t') or 0), 'api': r.get('api_time'), 'think': r.get('think_time'),
                        'inp': int(r.get('in') or 0), 'out': int(r.get('out') or 0), 'reasoning': None, 'cached': None,
                        'hids': r.get('hash_ids') or [], 'tools': [], 'finish': r.get('stop'), 'status': None,
                        'model': r.get('model')})
    add(w.get('requests', []), 'main')
    out.sort(key=lambda r: r['t'])
    return out


def _from_steps(path, default_model):
    reqs = []
    for line in open(path):
        s = json.loads(line)
        kinds = [tool_kind(tc.get('name'), tc.get('args_preview') or tc.get('args')) for tc in (s.get('tool_calls') or [])]
        reqs.append({'agent': s.get('agent_id') or 'main', 't': float(s.get('t_start') or 0), 'api': s.get('api_time'),
                     'think': s.get('think_time'), 'inp': int(s.get('input_tokens') or 0), 'out': int(s.get('output_tokens') or 0),
                     'reasoning': None, 'cached': s.get('cached_tokens'), 'hids': s.get('hash_ids') or [], 'tools': kinds,
                     'finish': s.get('finish_reason'), 'status': s.get('http_status'), 'model': default_model})
    reqs.sort(key=lambda r: r['t'])
    return reqs


def iter_sessions(sessions_root, harness_root, sets=None, home=None, limit=None):
    """Yield dict(session_id, set, agent, model, task, source, timing, reqs, relay, sealed_hint)."""
    home = home or os.path.expanduser('~')
    for ds in (sets or DEFAULT_SETS):
        if ds == 'harness':
            continue
        dirs = sorted(glob.glob(os.path.join(sessions_root, ds, '*')))
        if limit:
            dirs = dirs[:limit]
        for d in dirs:
            mp = os.path.join(d, 'meta.json')
            if not os.path.exists(mp):
                continue
            meta = json.load(open(mp))
            meta.setdefault('dataset', ds)
            models = meta.get('models') or []
            sp, wp = os.path.join(d, 'steps.jsonl'), os.path.join(d, 'weka.json')
            if meta.get('source') == 'recorded' and os.path.exists(sp):
                reqs = _from_steps(sp, models[0] if models else None)
            elif os.path.exists(wp):
                reqs = _flatten_weka(json.load(open(wp)))
            elif os.path.exists(sp):
                reqs = _from_steps(sp, models[0] if models else None)
            else:
                continue
            if not reqs:
                continue
            mc = Counter(model_family(r['model'] or (models[0] if models else None)) for r in reqs)
            model = mc.most_common(1)[0][0]
            relay = _relay_rows(meta.get('raw_dir'), home) if meta.get('source') == 'recorded' else []
            yield {'session_id': meta.get('session_id') or os.path.basename(d), 'set': ds,
                   'agent': agent_label(meta, model), 'model': model, 'task': task_label(meta),
                   'source': meta.get('source'), 'timing': meta.get('timing') or 'unknown',
                   'title': meta.get('task_title') or '', 'reqs': reqs, 'relay': relay,
                   'public': ds in PUBLIC_SETS}
    if harness_root and (sets is None or 'harness' in sets):
        yield from iter_harness(harness_root, limit)


def iter_harness(root, limit=None):
    idx = json.load(open(os.path.join(root, 'traces', 'agents_index.json')))
    rows = [r for r in idx['rows'] if r.get('phase') == 'official_k1' and not r.get('infra_failure') and r.get('model')]
    if limit:
        rows = rows[:limit]
    for r in rows:
        tid, arm = r['trace_id'], r['arm']
        wp = os.path.join(root, 'traces', 'agentx', arm, tid + '.json')
        if not os.path.exists(wp):
            continue
        reqs = _flatten_weka(json.load(open(wp)))
        sc = os.path.join(root, 'traces', 'sidecars', tid + '.viewer.json')
        if os.path.exists(sc):
            steps = json.load(open(sc)).get('steps') or {}
            for i, q in enumerate(reqs):
                st = steps.get(str(i)) or {}
                tcs = st.get('tool_calls') or []
                q['tools'] = [tool_kind(tc.get('name'), tc.get('args')) for tc in tcs]
        relay = []
        for p in glob.glob(os.path.join(root, 'traces', 'raw', f"{arm}__{r['trial']}", 'relay', 'relay.jsonl')):
            relay = _relay_rows(os.path.dirname(os.path.dirname(p)), '')
        # successful relay rows carry reasoning tokens in request order
        ok = [x for x in relay if ok_status(x['status'])]
        if len(ok) == len(reqs):
            for q, x in zip(reqs, ok):
                q['reasoning'] = x['reasoning']
                q['cached'] = x['cached']
                q['status'] = 200
                q['finish'] = x['finish'] or q['finish']
        yield {'session_id': tid, 'set': 'harness', 'agent': 'Octos-' + arm.split('-')[-1], 'model': model_family(r['model']),
               'task': HARNESS_TASK.get(r['bench'], r['bench']), 'source': 'recorded', 'timing': 'measured',
               'title': '', 'reqs': reqs, 'relay': relay, 'public': True,
               'harness': {'reward': r.get('reward'), 'failed_requests': r.get('failed_requests'),
                           'proxy_refusals': r.get('proxy_refusals'), 'provider_402': r.get('provider_402')}}


# ---------------------------------------------------------------- per-session derived numbers

def _lead(h, seen):
    """Number of leading blocks of h present in `seen`. Hash ids are chained (a block id
    encodes its whole prefix), so membership is monotone and a binary search is exact."""
    lo, hi = 0, len(h)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if h[mid - 1] in seen:
            lo = mid
        else:
            hi = mid - 1
    return lo


def annotate(sess):
    """Adds reuse / suffix / pause fields to each request, in place."""
    last_by_agent = {}
    seen = set()
    for q in sess['reqs']:
        h = q['hids']
        prev = last_by_agent.get(q['agent'])
        adj = _lead(h, set(prev['hids'])) if prev else 0
        best = max(adj, _lead(h, seen))
        q['reuse_adj'] = min(adj * BLOCK, q['inp'])
        q['reuse_best'] = min(best * BLOCK, q['inp'])
        q['suffix'] = q['inp'] - q['reuse_adj']
        q['first_of_agent'] = prev is None
        q['retry'] = bool(prev and h and prev['hids'] == h)
        q['end'] = q['t'] + float(q['api'] or 0)
        q['prefix_parent_blocks'] = best
        last_by_agent[q['agent']] = q
        seen.update(h)
    return sess


def peak_inflight(reqs):
    ev = []
    for q in reqs:
        if q['api'] is None:
            continue
        ev.append((q['t'], 1))
        ev.append((q['end'], -1))
    ev.sort(key=lambda x: (x[0], x[1]))
    cur = peak = 0
    for _, d in ev:
        cur += d
        peak = max(peak, cur)
    return peak


def overlap_share(reqs):
    iv = sorted((q['t'], q['end']) for q in reqs if q['api'] is not None)
    if len(iv) < 2:
        return 0.0
    over = 0
    max_end = iv[0][1]
    flags = [False] * len(iv)
    for i in range(1, len(iv)):
        if iv[i][0] < max_end - 1e-6:
            flags[i] = True
            # mark the earlier one too
            j = i - 1
            while j >= 0 and iv[j][1] > iv[i][0] and not flags[j]:
                flags[j] = True
                j -= 1
        max_end = max(max_end, iv[i][1])
    over = sum(flags)
    return over / len(iv)
