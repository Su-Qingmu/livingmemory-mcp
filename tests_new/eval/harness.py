"""Offline recall-quality harness for the standalone port layer (marker: eval).

Adapted from the upstream tests/eval approach (scripts/eval_recall +
baseline.json): synthetic memories, a deterministic char-bigram embedding and
exact cosine ranking.  It guards ranking/threshold regressions of the harness
and the fake stack; it must NOT be read as a measurement of real semantic
recall quality - the parity layer (ADR-015) covers that once both engines run.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

DIM = 64
NEGATIVE_THRESHOLD = 0.55
TOLERANCE = 0.02

# (doc_id, text) - Chinese and Chinese-English mixed, distinct topics.
CORPUS = (
    ("doc-01", "番茄工作法把早晨切成二十五分钟专注块"),
    ("doc-02", "部署窗口固定在每周二上午九点协调世界时"),
    ("doc-03", "评审会议安排在周四下午三点线上进行"),
    ("doc-04", "旧版接口 api.example.com/v1 已于上季度下线"),
    ("doc-05", "新接口 api.example.com/v2 支持批量检索"),
    ("doc-06", "租约合同有效期覆盖二零二六年整年"),
    ("doc-07", "用户偏好浅色主题与较小字号"),
    ("doc-08", "使用 faiss 建索引时维度必须与向量一致"),
    ("doc-09", "混合检索默认用 RRF k=60 融合多路结果"),
    ("doc-10", "每日站会记录同步到共享空间 shared:main"),
    ("doc-11", "备份策略每天凌晨三点滚动保留七天"),
    ("doc-12", "权限模型按空间授予读写令牌 grants"),
)

# (query, expected doc_ids); the last two are negative queries with no match.
QUERIES = (
    ("番茄工作法 专注", ("doc-01",)),
    ("部署窗口 周二", ("doc-02",)),
    ("评审会议 周四", ("doc-03",)),
    ("api.example.com/v1 下线", ("doc-04",)),
    ("新接口 批量检索", ("doc-05",)),
    ("租约合同 有效期", ("doc-06",)),
    ("浅色主题 字号", ("doc-07",)),
    ("faiss 索引 维度", ("doc-08",)),
    ("RRF k=60 融合", ("doc-09",)),
    ("备份 保留七天", ("doc-11",)),
    ("量子纠缠显微镜参数", ()),
    ("珊瑚礁潜水教练执照", ()),
)


def _bigrams(text: str) -> list:
    cleaned = "".join(ch.lower() for ch in text if not ch.isspace())
    grams = [cleaned[i : i + 2] for i in range(len(cleaned) - 1)]
    return grams or ([cleaned] if cleaned else [])


def embed(texts: list) -> list:
    """Deterministic char-bigram hashing embedding (no network, no model)."""
    out = []
    for text in texts:
        vec = [0.0] * DIM
        for gram in _bigrams(text):
            idx = sum(ord(c) * (i + 1) for i, c in enumerate(gram)) % DIM
            vec[idx] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        out.append([v / norm for v in vec])
    return out


def _cosine(a: list, b: list) -> float:
    return sum(x * y for x, y in zip(a, b))


@dataclass(frozen=True, slots=True)
class RankedDoc:
    doc_id: str
    score: float


def rank(query: str, doc_vectors: dict) -> list:
    qv = embed([query])[0]
    scored = [RankedDoc(doc_id, _cosine(qv, dv)) for doc_id, dv in doc_vectors.items()]
    scored.sort(key=lambda r: (-r.score, r.doc_id))
    return scored


def _mrr_at_k(ranked_ids: list, expected: tuple, k: int) -> float:
    for pos, doc_id in enumerate(ranked_ids[:k], start=1):
        if doc_id in expected:
            return 1.0 / pos
    return 0.0


def _ndcg_at_k(ranked_ids: list, expected: tuple, k: int) -> float:
    if not expected:
        return 0.0
    dcg = sum(
        1.0 / math.log2(pos + 1)
        for pos, doc_id in enumerate(ranked_ids[:k], start=1)
        if doc_id in expected
    )
    ideal = sum(1.0 / math.log2(pos + 1) for pos in range(1, min(len(expected), k) + 1))
    return dcg / ideal if ideal else 0.0


def run_eval() -> tuple:
    """Run the offline evaluation; returns (metrics, checks).

    checks is a list of {name, value, baseline, passed} dicts for every
    guarded metric, using the committed baseline and TOLERANCE.
    """
    import json
    from pathlib import Path

    baseline_path = Path(__file__).resolve().parent / "baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    doc_vectors = {doc_id: embed([text])[0] for doc_id, text in CORPUS}
    latencies = []
    recalls, mrrs, ndcgs = [], [], []
    negative_injections = 0
    negative_queries = 0
    for query, expected in QUERIES:
        t0 = time.perf_counter()
        ranked = rank(query, doc_vectors)
        latencies.append((time.perf_counter() - t0) * 1000.0)
        ranked_ids = [r.doc_id for r in ranked]
        if not expected:
            negative_queries += 1
            if ranked and ranked[0].score >= NEGATIVE_THRESHOLD:
                negative_injections += 1
            continue
        hits = [doc_id for doc_id in ranked_ids[:5] if doc_id in expected]
        recalls.append(len(hits) / len(expected))
        mrrs.append(_mrr_at_k(ranked_ids, expected, 10))
        ndcgs.append(_ndcg_at_k(ranked_ids, expected, 5))
    latencies.sort()
    p95 = latencies[max(0, math.ceil(0.95 * len(latencies)) - 1)]
    metrics = {
        "recall@5": sum(recalls) / len(recalls) if recalls else 0.0,
        "mrr@10": sum(mrrs) / len(mrrs) if mrrs else 0.0,
        "ndcg@5": sum(ndcgs) / len(ndcgs) if ndcgs else 0.0,
        "negative_queries": negative_queries,
        "negative_injection_rate": negative_injections / negative_queries
        if negative_queries
        else 0.0,
        "p95_ms": p95,
    }
    checks = []
    for key in ("recall@5", "mrr@10", "ndcg@5"):
        base = baseline[key]
        checks.append(
            {
                "name": key,
                "value": metrics[key],
                "baseline": base,
                "passed": metrics[key] >= base - TOLERANCE,
            }
        )
    return metrics, checks
