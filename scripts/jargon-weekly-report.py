#!/usr/bin/env python3
"""Weekly jargon prevalence scan across all four digest cache sources.

Scans the 14-day window ending today, counts registry-term hits, ranks by
prevalence, computes trend vs the prior 14-day baseline, detects unknown
ALL-CAPS acronyms with example context, and writes a JSON snapshot atomically
to /opt/data/cache/jargon-prevalence-YYYY-MM-DD.json (same schema as prior runs).

Usage:
    python3 /opt/data/scripts/jargon-weekly-report.py [YYYY-MM-DD]
"""
import json, os, re, datetime, sys, tempfile
from collections import defaultdict

CACHE_BASE = "/opt/data/cache"
REG_PATH = "/opt/data/references/jargon-registry.json"
OUT_PREFIX = "/opt/data/cache/jargon-prevalence-"

# Tokens that are shouted English / section headers / venue noise, never jargon candidates.
NOISE = {
    'THE','AND','ARE','OFF','NEW','NOT','ALL','OUT','WHY','HOW','WHAT','WHO','NOW','YET',
    'NOTE','INFO','SPLIT','THEORY','CODE','NEWS','UPDATE','THAT','THIS','TRYING','CARE',
    'USE','TASKS','LANGUAGE','ANALYSIS','PRO','CON','WITH','FROM','INTO','OVER','MORE',
    'BEST','FREE','OPEN','DONE','ONLY','JUST','LIKE','MOST','SOME','THEY','THEM','YOUR',
    'TRUE','FULL','FAST','SLOW','HARD','EASY','GOOD','BAD','BIG','HUGE','REAL','FAKE',
    'EDIT','LIVE','DEAD','HELP','WORK','TEST','DATA','TEXT','FILE','LINK','POST','PAGE',
    'RATE','COST','FUND','TEAM','PLAN','STOP','START','WHEN','WHERE','THAN','THEN','ALSO',
    'MINI','HELLISH','TINY','WOW','YES','LOL','WTF','README','TODO','PART','SAVE','LOAD',
    'BUILD','SHIP','DEBUG','ISSUE','STACK','CLOUD','LOCAL','MODEL','TOKEN','AGENTS','TOOL',
    'TALK','CHAT','HOUR','WEEK','YEAR','MONTH','DAYS','TIME','NAME','USER','CASE','TYPE',
    'SIDE','BACK','NEXT','LAST','FIRST','LIST','MAP','SET','PUT','GET','ADD','RUN','SEE',
    'MAY','CAN','WILL','HAS','HAD','WAS','NOT','ITS','OUR','HIS','HER','OUT','BASIC',
    'OLD','REALLY','BREAKING','RESET','SUPER','MATCH','STEM','OSS','INFO','HDR','TRUE',
}

# Companies, agencies, publications, job titles, people: real words, but not jargon.
ENTITY = {
    'AMD','NVIDIA','INTEL','INTC','ARM','MSFT','GOOGL','GOOG','META','TSLA','AMZN','AAPL',
    'CEO','CFO','CTO','COO','MIT','NIST','NSA','CIA','WSJ','NYT','FT','SAP','ASML','AWS',
    'GCP','IBM','NHTSA','FDA','SEC','DOJ','EU','UK','US','USA','GDP','IPO','VC','ETF','SSN',
    'DHH','YC','HVF','AGY','ANT','OAI','SMIC','GCC','QQQ','SOX','BIS','CSIS','CAIS_ORG',
}

# Words that appear as ALL-CAPS only because a line was uppercased (headlines, shouty tweets).
def _is_shouted(tok, txt):
    """True when the token is really an ordinary lowercase word in this corpus."""
    return len(re.findall(r'\b' + re.escape(tok.lower()) + r'\b', txt)) >= 3

def main():
    report_date = sys.argv[1] if len(sys.argv) > 1 else datetime.date.today().isoformat()
    end = datetime.date.fromisoformat(report_date)
    cur_start = end - datetime.timedelta(days=13)
    pre_end = cur_start - datetime.timedelta(days=1)
    pre_start = pre_end - datetime.timedelta(days=13)

    reg = json.load(open(REG_PATH))
    terms = reg['terms']

    # Source config: cache root -> file name under YYYY/MM/DD/ path, OR a flat
    # dated archive where the file name itself carries the date ({DATE} placeholder).
    # xdigest uses tweets-raw.txt (matches prior-week baselines); hn-brief/arxiv/ai-news use formatted-digest.txt.
    # hn-brief daily cache stopped writing under hn-brief/YYYY/MM/DD on 2026-08-16; the
    # pipeline now persists its digest to the flat hn-brief-email archive, so scan both.
    sources = {
        'hn-brief': [('hn-brief', 'formatted-digest.txt'), ('hn-brief-email', '{DATE}.txt')],
        'xdigest':   [('xdigest', 'tweets-raw.txt')],
        'arxiv':     [('arxiv', 'formatted-digest.txt')],
        'ai-news':   [('ai-news', 'formatted-digest.txt')],
    }

    def collect(spec, win_start, win_end):
        root_name, fname = spec
        found = []
        root = os.path.join(CACHE_BASE, root_name)
        if not os.path.isdir(root):
            return found
        if '{DATE}' in fname:
            d = win_start
            while d <= win_end:
                path = os.path.join(root, fname.replace('{DATE}', d.isoformat()))
                if os.path.isfile(path):
                    found.append((d, path))
                d += datetime.timedelta(days=1)
            return found
        for dp, dn, fn in os.walk(root):
            if fname not in fn:
                continue
            m = re.search(r'/(\d{4})/(\d{2})/(\d{2})(?:/|$)', dp)
            if not m:
                continue
            d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if win_start <= d <= win_end:
                found.append((d, os.path.join(dp, fname)))
        return found

    def scan_window(win_start, win_end):
        """Return (term_stats, unknown_ctx) for one window.
        term_stats: term -> {count, days(set of ISO dates), sources(set), byday{MM-DD:int}}
        unknown_ctx: acronym -> {'count':int, 'examples':[line snippets]}
        """
        term_stats = {}
        unknown = defaultdict(lambda: {'count': 0, 'examples': []})
        # precompile patterns
        pats = {}
        for t in terms:
            try:
                pats[t] = re.compile(r'\b' + re.escape(t) + r'\b(?![a-z])')
            except re.error:
                continue
        for src, specs in sources.items():
            for spec in specs:
                for d, path in collect(spec, win_start, win_end):
                    try:
                        txt = open(path, encoding='utf-8', errors='replace').read()
                    except Exception as e:
                        print(f"ERR reading {path}: {e}", file=sys.stderr)
                        continue
                    daykey = d.strftime('%Y-%m-%d')
                    mmdd = d.strftime('%m-%d')
                    for t, pat in pats.items():
                        m = pat.search(txt)
                        if m:
                            st = term_stats.setdefault(t, {'count': 0, 'days': set(), 'sources': set(), 'byday': defaultdict(int), 'src_days': set(), 'by_src': defaultdict(int)})
                            hits = len(pat.findall(txt))
                            st['count'] += hits
                            st['by_src'][src] += hits
                            st['days'].add(d.isoformat())
                            st['sources'].add(src)
                            st['src_days'].add((src, d.isoformat()))
                            st['byday'][mmdd] += hits
                    # unknown all-caps acronyms 3-8 + their context lines
                    for mt in re.finditer(r'\b([A-Z][A-Z0-9]{2,7})\b', txt):
                        tk = mt.group(1)
                        if tk in terms or tk in NOISE or tk in ENTITY or _is_shouted(tk, txt):
                            continue
                        un = unknown[tk]
                        un['count'] += 1
                        if len(un['examples']) < 3:
                            start = max(0, mt.start()-70)
                            snippet = txt[start:mt.end()+90].replace('\n', ' ')
                            un['examples'].append(snippet.strip())
        return term_stats, unknown

    cur_stats, cur_unknown = scan_window(cur_start, end)
    pre_stats, _ = scan_window(pre_start, pre_end)

    files_cur = {s: sum(len(collect(spec, cur_start, end)) for spec in specs) for s, specs in sources.items()}
    files_pre = {s: sum(len(collect(spec, pre_start, pre_end)) for spec in specs) for s, specs in sources.items()}
    files_cur['total'] = sum(files_cur.values())
    files_pre['total'] = sum(files_pre.values())

    # Coverage differs between windows (job outages) and so does source mix, so a
    # raw day-count trend is mostly an artifact. Compare a source-balanced rate:
    # per-source mentions/file, averaged over sources that have data in BOTH windows.
    def src_rate(st, files):
        return {s: st['by_src'].get(s, 0) / files[s] for s in files if files.get(s, 0) > 0}

    def norm_trend(st, pt):
        cur = src_rate(st, files_cur)
        pre = src_rate(pt, files_pre)
        common = [s for s in cur if s in pre]
        if not common:
            return '↑'
        rc = sum(cur[s] for s in common) / len(common)
        rp = sum(pre[s] for s in common) / len(common)
        if rp == 0:
            return '↑' if rc > 0 else '→'
        ratio = rc / rp
        return '↑' if ratio >= 1.25 else ('↓' if ratio <= 0.8 else '→')

    # ---- assemble ranked report ----
    report = []
    for t, meta in terms.items():
        st = cur_stats.get(t)
        if not st:
            continue
        pt = pre_stats.get(t, {'count': 0, 'days': set(), 'byday': defaultdict(int), 'by_src': defaultdict(int)})
        n_days = len(st['days'])
        pre_days = len(pt['days'])
        arrow = '↑' if n_days > pre_days else ('↓' if n_days < pre_days else '→')
        report.append({
            'term': t,
            'count': st['count'],
            'days': sorted(st['days']),
            'n_days': n_days,
            'pre_n_days': pre_days,
            'pre_count': pt['count'],
            'trend': arrow,
            'trend_norm': norm_trend(st, pt),
            'trend_raw': arrow,
            'sources': sorted(st['sources']),
            'src_days': sorted(f"{s}:{d}" for s, d in st['src_days']),
            'byday': {k: v for k, v in sorted(st['byday'].items())},
            'saturated': bool(meta.get('saturated')),
            'first_seen': meta.get('first_seen'),
            'last_seen': meta.get('last_seen'),
        })
    report.sort(key=lambda x: (-x['count'], -x['n_days'], x['term']))

    out = {
        'report_date': report_date,
        'scan_period': f"{cur_start} to {end} (14 days)",
        'previous_window': f"{pre_start} to {pre_end} (14 days)",
        'files_scanned': files_cur,
        'files_scanned_previous': files_pre,
        'coverage_delta': files_cur['total'] - files_pre['total'],
        'trend_method': 'mentions per scanned file vs prior window, +/-25% deadband (raw day-count trend also in trend_raw)',
        'registered_terms_by_frequency': report,
        'unknown_acronyms': sorted(
            [{'acronym': k, 'count': v['count'], 'examples': v['examples']} for k, v in cur_unknown.items()],
            key=lambda x: -x['count']),
    }

    # ---- registry tracking update (skill contract: bump last_seen + seen_in) ----
    SEEN_IN_CAP = 80
    bumped = 0
    for r in report:
        meta = terms.get(r['term'])
        if meta is None:
            continue
        existing = meta.get('seen_in') or []
        seen = list(dict.fromkeys(existing + r['src_days']))
        if seen != existing:
            meta['seen_in'] = seen[-SEEN_IN_CAP:]
            bumped += 1
        if r['days'] and (not meta.get('last_seen') or max(r['days']) > str(meta.get('last_seen'))):
            meta['last_seen'] = max(r['days'])
    if bumped:
        reg['last_updated'] = report_date
        tmp_reg = REG_PATH + '.tmp'
        with open(tmp_reg, 'w', encoding='utf-8') as fh:
            json.dump(reg, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_reg, REG_PATH)
    print(f"Registry: bumped seen_in/last_seen for {bumped} terms", file=sys.stderr)

    # ---- atomic write to cache ----
    tmp = os.path.join(CACHE_BASE, f".jargon-prevalence-{report_date}.tmp")
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(out, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, f"{OUT_PREFIX}{report_date}.json")
    print(f"Snapshot cached at {OUT_PREFIX}{report_date}.json", file=sys.stderr)

    # ---- human-readable report ----
    print("=" * 62)
    print("JARGON PREVALENCE REPORT")
    print(f"Window: {cur_start} .. {end}  (14 days) | Prior: {pre_start} .. {pre_end}")
    print("Files scanned (cur | pre):")
    for s in sources:
        print(f"  {s}: {files_cur[s]:2d} | {files_pre[s]:2d}")
    print(f"  TOTAL: {files_cur['total']} | {files_pre['total']}")
    print("=" * 62)
    print("\nREGISTERED TERMS (by mentions; trend = rate/files vs prior window):")
    for r in report:
        flag = ' [SAT]' if r['saturated'] else ''
        print(f"  {r['count']:4d} hits {r['n_days']:2d}d {r['trend_norm']}  {r['term']:<22} {','.join(r['sources'])}{flag}")
    print(f"\n  ({len(report)} registered terms matched in window)")
    print("\nUNKNOWN ALL-CAPS ACRONYMS (not in registry, by count):")
    for u in out['unknown_acronyms'][:40]:
        print(f"  {u['count']:4d}  {u['acronym']:<16} ex: {u['examples'][0][:80] if u['examples'] else ''}")

if __name__ == '__main__':
    main()
