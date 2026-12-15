"""Offline checks for recall behavior and possible cross-project duplicates."""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations

import recall


def evaluate(c, cfg, cases):
    """Each case starts a fresh context. No log, revival, agent or network calls."""
    if not isinstance(cases, list) or not cases:
        raise ValueError("需要非空评测数组")
    results = []
    for n, case in enumerate(cases, 1):
        op = case.get("op", "prompt")
        if op not in ("brief", "prompt", "search"):
            raise ValueError(f"#{n} 不支持 {op}")
        if not any(case.get(k) for k in ("want", "avoid", "contains", "absent")):
            raise ValueError(f"#{n} 缺少断言")
        req = dict(op=op, project=case.get("project", ""), query=case.get("query", ""),
                   preview=True, layers=["memories"])
        out = recall.call(c, cfg, req)
        ids = [mid[:8] for mid in out["ids"]]
        failures = []
        for key in ("want", "avoid", "contains", "absent"):
            values = case.get(key, [])
            if not isinstance(values, list) or not all(isinstance(x, str) and x for x in values):
                raise ValueError(f"#{n} {key} 应为非空字符串的列表")
            actual = ids if key in ("want", "avoid") else out["text"]
            if any((v in actual) != (key in ("want", "contains")) for v in values):
                failures.append(key)
        results.append({"case": n, "ids": ids, "chars": len(out["text"]), "failed": failures})
    return results


def duplicates(c, threshold=0.32, *, within_project=False):
    """Use an inverted index to compare related records without merging anything."""
    docs, by_term = {}, defaultdict(list)
    overlap = defaultdict(int)
    for m in c.execute("SELECT id, title, content, scope FROM memories WHERE status IN ('active','stale') ORDER BY id"):
        if within_project and not m["scope"].startswith("project:"):
            continue
        words = recall.terms(f"{m['title']} {m['content']}")
        docs[m["id"]] = (m["scope"], len(words))
        for word in words:
            by_term[(m["scope"] if within_project else "", word)].append(m["id"])
    for group in by_term.values():
        for a, b in combinations(group, 2):
            if within_project or docs[a][0] != docs[b][0]:
                overlap[a, b] += 1
    pairs = []
    for (a, b), common in overlap.items():
        score = 2 * common / (docs[a][1] + docs[b][1])
        if score >= threshold:
            pairs.append((score, a[:8], b[:8]))
    return sorted(pairs, reverse=True)
