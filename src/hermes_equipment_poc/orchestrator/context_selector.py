"""Deterministic extractive selection; no models, I/O or mutable shared state."""
from contextvars import ContextVar
from dataclasses import dataclass
import re
from time import perf_counter

from .validation import render_sources


@dataclass(frozen=True)
class Selection:
    enabled: bool = True
    max_sources: int = 8
    max_chars: int = 12000
    max_tokens: int = 4000

    def __post_init__(self):
        if type(self.enabled) is not bool or any(
            type(value) is not int or value < 1
            for value in (self.max_sources, self.max_chars, self.max_tokens)
        ):
            raise ValueError("Selection requires a boolean enabled flag and positive integer limits")


class ContextBudgetExceeded(ValueError):
    """Evidence exists but cannot safely fit, or mandatory context is too large."""


# Request-local so managed and project-specific dispatchers share the policy.
active = ContextVar('selection_trace', default=None)
word = re.compile(r'[\w]+(?:[-.:/][\w]+)*')
heading = re.compile(r'(?m)^#{1,6} [^\n]+')
critical = re.compile(r'예외|주의|금지|필수|단,|경우|조건|제외|경고|않|없|불가|금물|해야|하면|일 때|전에는|후에|\b(?:if|when|unless|except|warning|caution|must|not|never|without|before|after|required|prerequisite)\b', re.I)
cross_reference = re.compile(r'참조|참고|상기|하기|다음 절|이전 절|\b(?:see|refer|above|below|following|preceding)\b|\[[^\]\n]+\]\s*\[|(?m:^\s*\[[^\]\n]+\]:)', re.I)


def body(s):
    return s.get('code') or s.get('text') or ''


def excerpt(s, terms):
    value = body(s)
    if s.get('source_type') != 'document' or s.get('code') or '```' in value or '~~~' in value or str(s.get('file_name','')).lower().endswith('.pdf') or cross_reference.search(value):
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
    for rank,s,matches in rows:
        # Absence of a query identifier does not make a semantic hit irrelevant:
        # procedures and interlock conditions often live in a separate chunk.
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
        if len(selected) == policy.max_sources:
            break
    return selected


def within(messages, policy, counter):
    if counter:
        count = counter(messages)
        if type(count) is not int or count < 0:
            raise ValueError("Prompt token counter must return a non-negative integer")
        return count <= policy.max_tokens
    return sum(len(m['content']) for m in messages) <= policy.max_chars


def complete(provider, messages, role, *, source_ids=(), **kwargs):
    trace = active.get()
    if trace is None:
        return provider.complete(messages, **kwargs)
    if trace[0].enabled and not within(messages, trace[0], trace[1]):
        raise ContextBudgetExceeded("Prompt exceeds context budget; shorten conversation/project memory or increase the configured context limit")
    start = perf_counter()
    row = {'role':role, 'source_ids':list(source_ids), 'prompt_chars':sum(len(m['content']) for m in messages)}
    trace[2]['calls'].append(row)
    try:
        result = provider.complete(messages, **kwargs)
        row['prompt_tokens'] = (result.usage or {}).get('prompt_tokens')
        return result
    finally:
        row['elapsed_ms'] = round((perf_counter()-start)*1000, 2)
