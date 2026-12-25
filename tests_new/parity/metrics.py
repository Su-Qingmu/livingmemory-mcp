"""ADR-015 parity metrics: Recall@5 macro average, per-route stats, RRF fusion.

Frozen methodology (docs/standalone/architecture-decisions.md ADR-015):
* gate: macro-averaged Recall@5 >= 0.95 over the query set;
* per-route statistics for BM25 / Vector / Graph / Hybrid - any route below
  the gate counts as a regression and must be traced to a module;
* also record top-5 overlap and the pre/post RRF ranking delta.
All functions are pure so they are unit-testable without either engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field

GATE = 0.95
ROUTES = ("bm25", "vector", "graph", "hybrid")


def recall_at_k(expected_ids: set, got_ids, *, k: int = 5) -> float:
    """Fraction of `expected_ids` present in the top-k of `got_ids`."""
    if not expected_ids:
        raise ValueError("expected_ids must be non-empty for recall accounting")
    top = list(got_ids)[:k]
    return len(expected_ids.intersection(top)) / len(expected_ids)


def macro_average(values) -> float:
    values = list(values)
    if not values:
        raise ValueError("macro average over an empty query set is undefined")
    return sum(values) / len(values)


def top5_overlap(old_ids, new_ids, *, k: int = 5) -> float:
    """|old top-k ∩ new top-k| / k (ADR-015 top-5 overlap accounting)."""
    a, b = set(list(old_ids)[:k]), set(list(new_ids)[:k])
    return len(a & b) / k


def rrf_fuse(rankings: dict, *, k: int = 60, top_n: int = 5) -> list:
    """Reciprocal-rank fusion with the upstream k=60.

    `rankings` maps route name -> ranked id list.  Returns the fused ranking
    (top_n ids, descending fused score; ties broken by id ascending).
    """
    scores: dict = {}
    for ranking in rankings.values():
        for pos, mid in enumerate(ranking):
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (k + pos + 1)
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [mid for mid, _ in ordered[:top_n]]


@dataclass(frozen=True, slots=True)
class QueryParity:
    query: str
    expected: tuple
    hits_per_route: dict = field(default_factory=dict)  # route -> new hits
    legacy_hits: tuple = ()


@dataclass(frozen=True, slots=True)
class ParityReport:
    """Result of one parity run (ADR-015 accounting)."""

    queries: int
    macro_recall5: float  # fused macro Recall@5 (the gate metric)
    per_route: dict  # route -> macro Recall@5
    mean_top5_overlap: float
    rrf_changed: int  # queries where RRF fusion changed the fused top-5
    gate: float = GATE

    def meets_gate(self) -> bool:
        return self.macro_recall5 >= self.gate and not self.failing_routes()

    def failing_routes(self) -> list:
        return sorted(r for r, v in self.per_route.items() if v < self.gate)

    def to_dict(self) -> dict:
        return {
            "queries": self.queries,
            "macro_recall5": round(self.macro_recall5, 6),
            "per_route": {r: round(v, 6) for r, v in self.per_route.items()},
            "mean_top5_overlap": round(self.mean_top5_overlap, 6),
            "rrf_changed": self.rrf_changed,
            "gate": self.gate,
            "meets_gate": self.meets_gate(),
            "failing_routes": self.failing_routes(),
        }


def evaluate_parity(entries, *, routes=ROUTES, k: int = 5) -> ParityReport:
    """Compute the ADR-015 report over per-query parity entries.

    Each entry must expose: query (str), expected (set of ids), legacy_hits
    (iterable, the reference ranking) and hits_per_route (dict route -> new
    ranking).  The gate metric is the macro Recall@5 of the fused new ranking
    (RRF over the participating routes); per-route macro recalls are reported
    separately, and any route below the gate is a regression per ADR-015.
    """
    entries = list(entries)
    if not entries:
        raise ValueError("no parity entries to evaluate")
    fused_recalls = []
    per_route_values = {route: [] for route in routes}
    overlaps = []
    rrf_changed = 0
    for entry in entries:
        expected = set(entry.expected)
        if not expected:
            raise ValueError(f"query {entry.query!r} has empty expected set")
        fused = rrf_fuse({r: entry.hits_per_route.get(r, ()) for r in routes}, top_n=k)
        fused_recalls.append(recall_at_k(expected, fused, k=k))
        for route in routes:
            per_route_values[route].append(
                recall_at_k(expected, entry.hits_per_route.get(route, ()), k=k)
            )
        overlaps.append(top5_overlap(entry.legacy_hits, fused, k=k))
        legacy_top = list(entry.legacy_hits)[:k]
        if set(legacy_top) != set(fused):
            rrf_changed += 1
    return ParityReport(
        queries=len(entries),
        macro_recall5=macro_average(fused_recalls),
        per_route={
            route: macro_average(vals) for route, vals in per_route_values.items()
        },
        mean_top5_overlap=macro_average(overlaps),
        rrf_changed=rrf_changed,
    )
