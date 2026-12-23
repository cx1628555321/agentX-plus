"""Deterministic trace-quality rules. Pure functions, no I/O except loading the versioned config.

Rules read the trajectory only: relay status codes, failures/disconnects, tool calls and results, time and tokens.
Evaluation-framework annotations (Harbor exception class, infra_failure, provider_402, proxy_refusals) are never
read; they are held out as independent gold. The external outcome is used for exactly one thing: ``lucky``
(a pass whose process does not support it).

Input: a normalized session (see ``tq_session``)::

    {session_id, set, agent, model, task, timing, basis ('A' full content | 'B' tool names + result flags |
     'C' numbers only), outcome ('pass'|'fail'|'unknown'), duration_s, deliverables_expected, deliverables_n,
     report {cited, available} | None, urls_seen, profile {waste_tokens, total_tokens_incl_failed},
     failed: [{pos, status}],   # failed upstream calls; pos = index of the next turn (len(turns) = after the end)
     turns: [{agent, t, api, think, inp, out, hids, finish, status, retry,
              calls: [[name, kind, sig, writes]] | None,   # tool calls emitted by this turn's response
              res:   [[hash|None, err|None, err_class|None, chars]] | None}]}   # results of those calls

``calls``/``res`` are None when the source has no such information (never treated as "no calls").
"""
import json
import os
from collections import Counter, defaultdict

BLOCK = 64
STOP = {'stop', 'end_turn', 'stop_sequence', 'completed', 'complete', 'eos'}
LENGTH = {'length', 'max_tokens', 'model_length', 'max_output_tokens'}
VERDICTS = ['valid', 'lucky', 'loop', 'env_broken', 'truncated', 'incomplete']
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'config', 'rules-0.3.2.json')


def load_config(path=None):
    cfg = json.load(open(path or CONFIG_PATH))
    cfg['wall_budget_s'] = {k: v for k, v in cfg['wall_budget_s'].items() if not k.startswith('_')}
    return cfg


CFG = load_config()


def window_of(model, cfg=None):
    m = (model or '').lower()
    for k, v in (cfg or CFG)['context_windows']:
        if k in m:
            return v
    return None


def _lead(h, prev):
    n = min(len(h), len(prev))
    i = 0
    while i < n and h[i] == prev[i]:
        i += 1
    return i


# ------------------------------------------------------------------ metrics

def prefix_waste(turns, T, win):
    """Adjacent turns of the same agent: tokens of the previous turn's input that were not reused.
    Compaction forced by the context window (previous input >= forced_compaction_frac x window) is listed
    separately and not counted as waste."""
    last = {}
    reusable = broken = resend_tok = 0
    by = Counter()
    ev = []
    for i, q in enumerate(turns):
        h = q.get('hids') or []
        p = last.get(q['agent'])
        last[q['agent']] = q
        if p is None or not h or not p.get('hids'):
            continue
        ph = p['hids']
        if h == ph:
            resend_tok += q['inp']
            by['resend'] += q['inp']
            continue
        reuse_cap = min(len(ph) * BLOCK, q['inp'])
        adj = min(_lead(h, ph) * BLOCK, q['inp'])
        b = max(0, reuse_cap - adj)
        if b <= 0:
            reusable += reuse_cap
            continue
        if p['inp'] and q['inp'] < T['compaction_ratio'] * p['inp']:
            cause = 'forced_compaction' if win and p['inp'] >= T['forced_compaction_frac'] * win else 'compaction'
        else:
            cause = 'rewrite'
        by[cause] += b
        if cause != 'forced_compaction':
            reusable += reuse_cap
            broken += b
        if b >= 4096:
            ev.append({'turn': i, 'kind': 'prefix_break_' + cause, 'value': b})
    return {'reusable_tokens': reusable, 'broken_tokens': broken,
            'broken_by': {k: by.get(k, 0) for k in ('compaction', 'rewrite', 'resend', 'forced_compaction')},
            'resend_recompute_tokens': resend_tok,
            'broken_share': (broken / reusable) if reusable else None}, ev


def content_metrics(turns, basis, T):
    unk = {}
    has_calls = basis in ('A', 'B') and any(q.get('calls') is not None for q in turns)
    has_res_hash = basis == 'A'
    has_res_flag = basis in ('A', 'B') and any(q.get('res') is not None for q in turns)
    m = {}
    calls = [c for q in turns for c in (q.get('calls') or [])]
    m['tool_calls'] = len(calls) if has_calls else None
    if has_calls and calls:
        seen = set()
        dup = 0
        for c in calls:
            dup += c[2] in seen
            seen.add(c[2])
        m['dup_tool_call_share'] = dup / len(calls)
        m['max_same_call'] = max(Counter(c[2] for c in calls).values())
    else:
        m['dup_tool_call_share'] = m['max_same_call'] = None
        unk['dup_tool_call_share'] = 'no tool-call records in this source' if not has_calls else 'session made no tool calls'
    stale = [None] * len(turns)
    if has_res_hash:
        seen_h = set()
        with_res = stale_n = 0
        for i, q in enumerate(turns):
            hs = [x[0] for x in (q.get('res') or []) if x[0] is not None]
            if not hs:
                continue
            with_res += 1
            new = any(h not in seen_h for h in hs)
            seen_h.update(hs)
            stale[i] = not new
            stale_n += (not new)
        m['no_new_info_turn_share'] = (stale_n / with_res) if with_res else None
        if not with_res:
            unk['no_new_info_turn_share'] = 'no tool results'
    else:
        m['no_new_info_turn_share'] = None
        unk['no_new_info_turn_share'] = 'tool-result content not available in this source'
    if has_res_flag:
        res = [(i, x) for i, q in enumerate(turns) for x in (q.get('res') or []) if x[1] is not None]
        errs = [(i, x) for i, x in res if x[1]]
        m['tool_results'] = len(res)
        m['tool_error_rate'] = (len(errs) / len(res)) if res else None
        m['tool_env_error_n'] = sum(1 for _, x in errs if x[2] == 'env') if basis == 'A' else None
        if not res:
            unk['tool_error_rate'] = 'no tool results'
        by_agent = defaultdict(list)
        for i, q in enumerate(turns):
            by_agent[q['agent']].append(i)
        pos = {i: (a, k) for a, l in by_agent.items() for k, i in enumerate(l)}
        rec = 0
        for i, _ in errs:
            a, k = pos[i]
            if any(any(y[1] is False for y in (turns[j].get('res') or [])) for j in by_agent[a][k + 1:k + 1 + T['recover_turns']]):
                rec += 1
        m['tool_error_recovered_share'] = (rec / len(errs)) if errs else None
    else:
        for k in ('tool_results', 'tool_error_rate', 'tool_env_error_n', 'tool_error_recovered_share'):
            m[k] = None
        unk['tool_error_rate'] = 'tool results not available in this source'
    return m, unk, stale


def wait_metrics(sess, T):
    turns = sess['turns']
    none = {'api_time_share': None, 'tool_wait_share': None, 'long_pause_share': None}
    if sess.get('timing') != 'measured' or not turns:
        return none, {'wait': 'timing not measured (converted/synthetic timestamps)'}
    dur = sess.get('duration_s') or 0
    if dur <= 0:
        return none, {'wait': 'zero duration'}
    first = set()
    api = think = longp = 0.0
    for q in turns:
        api += float(q.get('api') or 0)
        if q['agent'] in first and q.get('think') is not None:
            t = float(q['think'])
            think += t
            longp += t if t > T['long_pause_s'] else 0
        first.add(q['agent'])
    c = lambda x: min(1.0, x / dur)  # noqa: E731  (sub-agents overlap; cap at 1)
    return {'api_time_share': c(api), 'tool_wait_share': c(think), 'long_pause_share': c(longp)}, {}


def grounding(sess):
    rep = sess.get('report')
    if not rep or not rep.get('available'):
        return {'cited_sources_n': None, 'ungrounded_citation_share': None}, \
               {'ungrounded_citation_share': 'track has no report deliverable' if not rep else rep.get('reason', 'report not available')}
    cited = rep.get('cited') or []
    if not cited:
        return {'cited_sources_n': 0, 'ungrounded_citation_share': None}, {'ungrounded_citation_share': 'report cites no URL'}
    seen = set(sess.get('urls_seen') or [])
    return {'cited_sources_n': len(cited), 'ungrounded_citation_share': sum(1 for u in cited if u not in seen) / len(cited)}, {}


# ------------------------------------------------------------------ rule signals

def loop_signals(turns, basis, stale, T):
    """Per agent (main and every sub-agent)."""
    ev = []
    n = len(turns)
    by_agent = defaultdict(list)
    for i, q in enumerate(turns):
        by_agent[q['agent']].append(i)
    for agent, idx in by_agent.items():
        tag = '' if agent == 'main' else '_subagent'
        if basis in ('A', 'B'):
            sig_turns = defaultdict(list)
            for i in idx:
                for c in turns[i].get('calls') or []:
                    sig_turns[c[2]].append(i)
            for ts in sig_turns.values():
                if len(ts) < T['loop_sig_repeat']:
                    continue
                stale_rep = sum(1 for i in ts[1:] if stale[i] is True) if basis == 'A' else len(ts) - 1
                if stale_rep >= T['loop_sig_stale']:
                    ev.append({'turn': ts[-1], 'kind': 'dup_call_sig' + tag, 'value': len(ts)})
            run = best = 0
            best_end = -1
            seen_sig = set()
            for i in idx:
                cs = turns[i].get('calls') or []
                new_call = any(c[2] not in seen_sig for c in cs)
                seen_sig.update(c[2] for c in cs)
                if (stale[i] is True and not new_call) or (stale[i] is None and cs and not new_call):
                    run += 1
                    if run > best:
                        best, best_end = run, i
                else:
                    run = 0
            if best >= T['loop_stale_run']:
                ev.append({'turn': best_end, 'kind': 'no_new_info_run' + tag, 'value': best})
        run = best = 0
        best_end = -1
        for i in idx:
            run = run + 1 if turns[i].get('retry') else 0
            if run > best:
                best, best_end = run, i
        if best >= T['loop_resend_run']:
            ev.append({'turn': best_end, 'kind': 'identical_resend_run' + tag, 'value': best})
    terminal = any(e['turn'] >= n - T['loop_tail'] for e in ev)
    return ev, terminal


def evaluate(sess, cfg=None):
    cfg = cfg or CFG
    T = cfg['thresholds']
    turns = sess['turns']
    basis = sess['basis']
    n = len(turns)
    mains = [i for i, q in enumerate(turns) if q['agent'] == 'main'] or list(range(n))
    last = turns[mains[-1]] if mains else None
    last_finish = (last.get('finish') or None) if last else None
    final_known = last_finish is not None
    final_stop = final_known and str(last_finish).lower() in STOP
    pending_call = final_known and not final_stop and str(last_finish).lower() not in LENGTH
    outcome = sess.get('outcome') if sess.get('outcome') in ('pass', 'fail') else None
    win = window_of(sess.get('model'), cfg)
    if win and any(q['inp'] > win for q in turns[:-1]):
        win = None  # an earlier turn already exceeded the assumed window: the assumption is wrong here
    unknown = {}

    pm, pev = prefix_waste(turns, T, win)
    cm, cunk, stale = content_metrics(turns, basis, T)
    wm, wunk = wait_metrics(sess, T)
    gm, gunk = grounding(sess)
    for u in (cunk, wunk, gunk):
        unknown.update(u)
    prof = sess.get('profile') or {}
    tot = prof.get('total_tokens_incl_failed')
    eff = (1 - prof['waste_tokens'] / tot) if tot else None
    if eff is None:
        unknown['effective_output_ratio'] = 'no token totals'
    metrics = {'requests': n, 'main_turns': sum(1 for q in turns if q['agent'] == 'main'),
               'subagents': len({q['agent'] for q in turns} - {'main'}),
               'identical_resend_n': sum(1 for q in turns if q.get('retry')),
               'failed_upstream_n': len(sess.get('failed') or []),
               'effective_output_ratio': eff, 'last_finish': last_finish,
               'span_s': sess.get('duration_s')}
    for d in (cm, pm, wm, gm):
        metrics.update(d)
    if basis != 'A' and not sess.get('failed') and not any(q.get('status') is not None for q in turns):
        metrics['failed_upstream_n'] = None  # no HTTP status recorded: 0 would read as 'no failures'
        unknown['failed_upstream_n'] = 'source records no HTTP status for model calls; failed upstream calls cannot be counted'

    hits = {}  # rule -> evidence list (every rule that fires, regardless of priority)

    # R1 env_broken: upstream failures at the end / environment-class tool errors at the end
    ev = []
    failed = sess.get('failed') or []
    tail_failed = [f for f in failed if f['pos'] >= n]
    if len(tail_failed) >= T['env_tail_failed'] or (tail_failed and not final_stop):
        ev.append({'turn': n, 'kind': 'tail_upstream_failures', 'value': len(tail_failed)})
        ev += [{'turn': n, 'kind': 'status_%s' % f.get('status'), 'value': 1} for f in tail_failed[:3]]
    if basis == 'A':
        res = [(i, x) for i, q in enumerate(turns) for x in (q.get('res') or []) if x[1] is not None]
        envs = [(i, x) for i, x in res[-T['env_tool_window']:] if x[1] and x[2] == 'env']
        if len(envs) >= T['env_tool_min'] and not any(x[1] is False for i, x in res if i > envs[-1][0]) and not final_stop:
            ev.append({'turn': envs[-1][0], 'kind': 'tool_env_errors_tail', 'value': len(envs)})
    if ev:
        hits['R1'] = ev

    # R2 truncated: output budget, context window, wall-clock budget (configuration input)
    ev = []
    if last and str(last_finish).lower() in LENGTH:
        ev.append({'turn': mains[-1], 'kind': 'finish_length', 'value': last.get('out')})
    if last and win and last['inp'] >= T['window_frac'] * win and not final_stop:
        ev.append({'turn': mains[-1], 'kind': 'input_near_window', 'value': last['inp']})
    if last and win and last['inp'] >= 0.8 * win and any(f.get('status') in (400, 413) for f in tail_failed):
        ev.append({'turn': n, 'kind': 'over_window_reject', 'value': 1})
    bud = sess.get('task_budget_s') or cfg['wall_budget_s'].get(sess.get('task'))
    span = sess.get('duration_s')
    if bud and sess.get('timing') == 'measured' and span and span >= T['budget_frac'] * bud and not final_stop:
        ev.append({'turn': -1, 'kind': 'wall_budget', 'value': round(span)})
    if ev:
        hits['R2'] = ev

    # R3 loop / no progress (per agent, sub-agents included)
    loop_ev, loop_terminal = loop_signals(turns, basis, stale, T)
    if loop_ev:
        hits['R3' if (loop_terminal or not final_stop) else 'R3r'] = loop_ev

    # R4 incomplete: the main agent stopped on a pending tool call / deliverable missing
    ev = []
    if pending_call:
        ev.append({'turn': mains[-1], 'kind': 'last_finish_not_stop', 'value': 1})
    if sess.get('deliverables_expected') and not sess.get('deliverables_n'):
        ev.append({'turn': -1, 'kind': 'deliverable_missing', 'value': 0})
    if ev:
        hits['R4'] = ev

    # R5 lucky: external pass without process support
    ev = []
    if basis == 'A':
        res_all = [(i, x) for i, q in enumerate(turns) for x in (q.get('res') or []) if x[1] is not None]
        if cm.get('tool_calls') and not any(x[1] is False for _, x in res_all):
            ev.append({'turn': -1, 'kind': 'no_clean_observation', 'value': 0})
        if res_all and res_all[-1][1][1] and final_stop:
            ev.append({'turn': res_all[-1][0], 'kind': 'finished_on_error', 'value': 1})
    us = gm.get('ungrounded_citation_share')
    if us is not None and us > T['lucky_ungrounded']:
        ev.append({'turn': -1, 'kind': 'ungrounded_citations', 'value': round(us, 3)})
    if ev:
        hits['R5' if outcome == 'pass' else 'R5u'] = ev
    if outcome is None:
        unknown['lucky'] = 'no external outcome (grader score) for this session; lucky is only decided when one exists'
    elif basis != 'A':
        unknown['lucky'] = 'process content not available in this source'

    order = [('R1', 'env_broken'), ('R2', 'truncated'), ('R3', 'loop'), ('R4', 'incomplete'), ('R5', 'lucky')]
    verdict, rule = 'valid', 'R6'
    for r, v in order:
        if r in hits:
            verdict, rule = v, r
            break
    flag_names = {'R1': 'env_broken', 'R2': 'truncated', 'R3': 'loop', 'R3r': 'loop_episode_recovered',
                  'R4': 'incomplete', 'R5': 'lucky', 'R5u': 'unsupported_final'}
    flags = []
    evidence = list(hits.get(rule, []))
    for r in ('R1', 'R2', 'R3', 'R3r', 'R4', 'R5', 'R5u'):
        if r in hits:
            flags.append('rule:' + flag_names[r])
            for e in hits[r]:
                if not e['kind'].startswith('status_'):
                    flags.append(e['kind'])
            if r != rule:
                evidence.extend(hits[r])
    if not final_known:
        flags.append('final_state_unknown')
    if basis == 'C':
        flags.append('numbers_only')
        if 'R4' in hits:
            flags.append('capture_boundary_uncertain')  # third-party log may simply end mid-turn
    if pm['broken_share'] is not None and pm['broken_share'] > 0.2:
        flags.append('cache_waste_high')
    if pm['broken_by']['forced_compaction']:
        flags.append('forced_compaction')
    if cm.get('tool_error_rate') is not None and cm['tool_error_rate'] > 0.3:
        flags.append('tool_error_high')
    evidence.extend(pev[:5])
    flags = list(dict.fromkeys(flags))

    score, parts, cov = process_score(metrics, cfg)
    metrics['score_parts'] = parts
    metrics['score_coverage'] = cov
    metrics['unknown_reason'] = unknown
    return {'verdict': verdict, 'verdict_rule': rule, 'process_score': score, 'metrics': metrics,
            'flags': flags, 'evidence': evidence}


def process_score(m, cfg=None):
    W = (cfg or CFG)['weights_candidate']
    parts = {}
    if m.get('dup_tool_call_share') is not None or m.get('no_new_info_turn_share') is not None:
        parts['redundancy'] = 1 - max(m.get('dup_tool_call_share') or 0, m.get('no_new_info_turn_share') or 0)
    if m.get('tool_error_rate') is not None:
        parts['tool'] = 1 - m['tool_error_rate'] * (1 - (m.get('tool_error_recovered_share') or 0))
    if m.get('broken_share') is not None:
        parts['cache'] = 1 - m['broken_share']
    if m.get('effective_output_ratio') is not None:
        parts['yield'] = max(0.0, m['effective_output_ratio'])
    if m.get('ungrounded_citation_share') is not None:
        parts['grounding'] = 1 - m['ungrounded_citation_share']
    cov = sum(W[k] for k in parts)
    parts = {k: round(v, 4) for k, v in parts.items()}
    if cov < (cfg or CFG)['min_score_coverage']:
        return None, parts, round(cov, 2)
    return round(100 * sum(W[k] * v for k, v in parts.items()) / cov, 1), parts, round(cov, 2)


def variant(cfg, key, delta):
    c = json.loads(json.dumps(cfg))
    v = c['thresholds'][key] + delta
    c['thresholds'][key] = round(v, 4) if isinstance(v, float) else v
    return c
