"""Deterministic extractive selection; no models, I/O or mutable shared state."""
from contextvars import ContextVar
from dataclasses import dataclass
import re
from time import perf_counter

from .validation import render_sources


@dataclass(frozen=True)
class Selection:
    enabled: bool = False
    max_sources: int = 8
    max_chars: int = 12000
    max_tokens: int = 4000

    def __post_init__(self):
        if min(self.max_sources, self.max_chars, self.max_tokens) < 1:
            raise ValueError("Selection limits must be positive")


# Request-local so managed and project-specific dispatchers share the policy.
active = ContextVar('selection_trace', default=None)
word = re.compile(r'[\w]+(?:[-.:/][\w]+)*')
heading = re.compile(r'(?m)^#{1,6} [^\n]+')
critical = re.compile(r'예외|주의|금지|필수|단,|경우|조건|제외|경고|unless|except|warning|caution|must|only if|do not|required|prerequisite', re.I)


def body(s):
    return s.get('code') or s.get('text') or ''


def excerpt(s, terms):
    value = body(s)
    if s.get('source_type') != 'document' or s.get('code') or '```' in value or '~~~' in value or str(s.get('file_name','')).lower().endswith('.pdf'):
        return s
    heads = list(heading.finditer(value))
    # Only omit unrelated sibling sections; keep preamble, complete tables,
    # and all conditional/exception sections. Ambiguous structure stays intact.
    if len(heads) < 2 or len({m[0].split(' ')[0] for m in heads}) != 1:
        return s
    pieces = [value[m.start():heads[i+1].start() if i+1<len(heads) else len(value)] for i,m in enumerate(heads)]
    hits = [bool(terms & set(word.findall(p.casefold()))) for p in pieces]
    if not any(hits):
        return s
    kept = [p for p,h in zip(pieces,hits) if h or critical.search(p)]
    return dict(s, text=value[:heads[0].start()] + '\n\n'.join(p.rstrip() for p in kept)) if len(kept)<len(pieces) else s


def select(sources, query, kind, policy, evidence_limit, fits):
    # Split ASCII identifiers from adjoining Korean particles.
    words = re.findall(r"[A-Za-z0-9_]+(?:[-.:/][A-Za-z0-9_]+)*|[가-힣]+", query)
    ids = {w.casefold() for w in words if any(c.isdigit() for c in w) or any(c in w for c in '._-') or (not w.isupper() and any(c.isupper() for c in w[1:]))}
    terms = ids or {w.casefold() for w in words if len(w)>2}
    rows = []
    for rank,s in enumerate(sources):
        if not body(s).strip():
            continue
        matches = ids & set(re.findall(r'[a-z0-9_]+(?:[-.:/][a-z0-9_]+)*', (body(s)+' '+str(s.get('method_name',''))).casefold()))
        rows.append((rank,s,matches))
    simple = kind == 'question' and len(ids)==1
    # Preserve top semantic hit even when its vocabulary differs. Upstream
    # ordering already incorporates retrieval scores; exact score breaks ties.
    rows.sort(key=lambda r:(-len(r[2]), -float(r[1].get('exact_score') or 0), r[0]))
    if kind in {'troubleshooting','code_change'}:
        # Give each available specialty one opportunity before repeated types.
        first = {}
        for row in rows:
            first.setdefault(row[1].get('source_type'), row[0])
        rows.sort(key=lambda row: row[0] not in first.values())
    selected, seen = [], set()
    have_exact = False
    for rank,s,matches in rows:
        if simple and have_exact and not matches and rank != 0:
            continue
        item = excerpt(s, terms) if kind == 'question' else s
        locator = ' | '.join(f'{k}={item[k]}' for k in ('page','slide','sheet','cell_range','revision','start_line','end_line') if item.get(k))
        if locator:
            item = dict(item, _selection_locator=locator)
        key = (tuple(item.get(k) for k in ('source_type','file_name','relative_path','file_path','document_id','repository','project','equipment','revision','page','sheet','slide','cell_range','section','start_line','end_line','method_name')),
               body(item).strip() if item.get("source_type") == "code" else "\n".join(line.rstrip() for line in body(item).strip().splitlines()))
        if key in seen:
            continue
        trial = selected + [item]
        if len(render_sources(trial)) > evidence_limit or not fits(trial):
            continue
        selected = trial
        seen.add(key)
        have_exact |= bool(matches)
        if len(selected) == policy.max_sources:
            break
    return selected


def within(messages, policy, counter):
    return (counter(messages) <= policy.max_tokens if counter else
            sum(len(m['content']) for m in messages) <= policy.max_chars)


def complete(provider, messages, role, *, source_ids=(), **kwargs):
    trace = active.get()
    if trace is None:
        return provider.complete(messages, **kwargs)
    start = perf_counter()
    row = {'role':role, 'source_ids':list(source_ids), 'prompt_chars':sum(len(m['content']) for m in messages)}
    trace[2]['calls'].append(row)
    try:
        result = provider.complete(messages, **kwargs)
        row['prompt_tokens'] = (result.usage or {}).get('prompt_tokens')
        return result
    finally:
        row['elapsed_ms'] = round((perf_counter()-start)*1000, 2)
