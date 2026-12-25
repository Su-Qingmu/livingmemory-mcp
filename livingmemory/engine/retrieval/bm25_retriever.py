"""BM25 retriever - upstream ``core/retrieval/bm25_retriever.py`` re-homed.

Copy-on-extract port (W2a, ADR-025).  Only the two host seams are replaced:

* ``aiosqlite`` / ``open_connection`` -> the frozen ``DocumentStore`` port.
  The engine layer must not touch SQLite (ADR-022 gate 2); the storage layer
  keeps the single writer connection, the FTS table and the ``bm25()`` call.
* ``from astrbot.api import logger`` -> ``livingmemory.logging.logger``.

Everything that decides a score is copied unchanged: the jieba tokenizer
call, the CJK bigram augmentation, the single-Han prefix rule, the FTS5 match
expression, the "filter before LIMIT" ordering and the [0, 1] normalisation
of the raw bm25 rank.

Scope mapping (ADR-025 §2): the upstream scope filter (session / unified
message origin) becomes the standalone `space_id` filter; the upstream
adapter filter has no counterpart in a host-less service and is therefore
not applied (upstream behaves the same way when no adapter context is set).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.ports.context import RequestContext
from livingmemory.ports.document_store import DocumentStore
from livingmemory.ports.types import DocumentQuery

# Same range as upstream: CJK Unified Ideographs (U+4E00 - U+9FFF).
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def is_single_han(query: str) -> bool:
    """Identify a literal single-character Chinese lookup."""
    term = query.strip()
    return len(term) == 1 and _CJK_RUN.fullmatch(term) is not None


_ALNUM_RUN = re.compile(r"[A-Za-z0-9]+")


def with_cjk_bigrams(tokens: list[str], text: str) -> list[str]:
    """在分词结果后追加细粒度匹配词元（与 kernel 索引侧同口径，C5 修复）。

    追加中文二字组、中文单字（停用词除外，使「北京」能命中
    「北边和京城」）与英文/数字连续段（使 ``hello`` 能命中
    ``hello-world``，清洗会把后者粘成 ``helloworld``）。

    Args:
        tokens: jieba 分词结果
        text: 原始文本

    Returns:
        追加细粒度词元后的列表（去重保序）
    """
    merged = dict.fromkeys(tokens)
    raw = str(text or "")
    for match in _CJK_RUN.finditer(raw):
        run = match.group(0)
        for char in run:
            if char not in TextProcessor.DEFAULT_STOPWORDS:
                merged[char] = None
        for i in range(len(run) - 1):
            merged[run[i : i + 2]] = None
    for match in _ALNUM_RUN.finditer(raw):
        part = match.group(0)
        if len(part) >= 2:
            merged[part] = None
    return list(merged)


@dataclass
class BM25Result:
    """文档路 BM25 检索结果（上游同名 dataclass，字段不变）。"""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


class BM25Retriever:
    """
    文档路 BM25 关键词检索器

    使用SQLite FTS5实现BM25算法的全文检索。
    主要特性:
    1. 使用TextProcessor进行中文分词和停用词过滤
    2. 支持通过space过滤（上游为 session_id / adapter 维度，见 ADR-025 §2）
    3. BM25分数自动归一化到[0,1]区间
    """

    def __init__(
        self,
        store: DocumentStore,
        text_processor: TextProcessor,
        config: dict[str, Any] | None = None,
    ):
        """
        初始化BM25检索器

        Args:
            store: 冻结的 DocumentStore 端口实现
            text_processor: 文本处理器实例
            config: 配置字典(可选)
        """
        self.store = store
        self.text_processor = text_processor
        self.config = config or {}
        self.fts_table = "livingmemory_memories_fts"
        self.doc_table = "documents"

    async def search(
        self,
        ctx: RequestContext,
        query: str,
        limit: int = 50,
        space_ids: tuple[str, ...] | None = None,
        persona_id: str | None = None,
        statuses: tuple[str, ...] = ("active",),
    ) -> list[BM25Result]:
        """
        执行BM25搜索

        Args:
            ctx: 请求上下文（授权与可见空间的唯一来源）
            query: 查询字符串
            limit: 返回结果数量
            space_ids: 允许读取的 space（None = ctx 可读的全部 space）
            persona_id: 人格过滤（可选）

        Returns:
            BM25Result列表,按归一化分数降序排列
        """
        if not query or not query.strip():
            return []
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")

        # 预处理查询（异步卸载 jieba 分词到线程池）
        tokens = await self.text_processor.tokenize_async(query, remove_stopwords=True)
        tokens = with_cjk_bigrams(tokens, query)
        if not tokens:
            return []

        # The built-in tokenizer emits every character. Keep standalone Han
        # terms, but avoid OR-ing each character of a longer phrase.
        if self.text_processor.tokenizer == "builtin":
            singles = {c for w in _CJK_RUN.findall(query) if len(w) <= 2 for c in w}
            tokens = [
                t
                for t in tokens
                if len(t) > 1 or t in singles or not _CJK_RUN.fullmatch(t)
            ]
        fts_query = " OR ".join(
            '"' + token.replace('"', '""') + '"' for token in tokens
        )
        if is_single_han(query):
            # Existing CJK bigrams also index the beginning of compound words.
            fts_query += "*"

        # Apply scope and status before LIMIT so other spaces cannot crowd out hits.
        spaces = ctx.resolve_read_spaces(space_ids)
        if not spaces:
            return []
        dq = DocumentQuery(
            space_ids=spaces,
            statuses=statuses,
            persona_id=persona_id,
        )
        hits = await self.store.search_fts(fts_query, limit=limit, query=dq)
        if not hits:
            return []
        docs = await self.store.get_many([hit.memory_id for hit in hits])
        by_id = {doc.memory_id: doc for doc in docs if doc.memory_id is not None}
        results: list[BM25Result] = []
        for hit in hits:
            doc = by_id.get(hit.memory_id)
            if doc is None:
                continue
            results.append(
                BM25Result(
                    doc_id=hit.memory_id,
                    score=hit.rank,
                    content=doc.text,
                    metadata=dict(doc.metadata),
                )
            )

        # 归一化分数到[0, 1]
        if results:
            # FTS5 bm25 分数越小越相关，归一化后分数越大越相关
            scores = [r.score for r in results]
            max_score = max(scores)
            min_score = min(scores)

            if max_score == min_score:
                for result in results:
                    result.score = 1.0
            else:
                score_range = max_score - min_score
                for result in results:
                    # 归一化: (max - score) / range
                    result.score = (max_score - result.score) / score_range

        return results
