"""Graph-memory data models - upstream core/models/graph_models.py re-homed (W2b2).

Copy-on-extract port (ADR-027).  The dataclasses, their field order, their
defaults and the three derived keys (node_key / edge_key /
semantic_edge_key) are copied unchanged - the graph store, the extractor and
both retrievers depend on those exact identities.

No host seam to replace: the upstream module imports nothing but the standard
library.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class GraphNode:
    """A canonical node inside the graph-memory layer."""

    node_type: str
    value: str
    canonical_value: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def node_key(self) -> str:
        return f"{self.node_type}:{self.canonical_value}"


@dataclass(slots=True)
class GraphEdge:
    """A graph edge extracted from one memory document."""

    source_key: str
    target_key: str
    relation_type: str
    source_memory_id: int
    confidence: float = 0.8
    weight: float = 1.0
    status: str = "active"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def edge_key(self) -> str:
        return (
            f"{self.source_key}|{self.relation_type}|"
            f"{self.target_key}|{self.source_memory_id}"
        )

    @property
    def semantic_edge_key(self) -> str:
        """Cross-memory edge identity, ignoring source_memory_id."""
        return f"{self.source_key}|{self.relation_type}|{self.target_key}"


@dataclass(slots=True)
class GraphEntry:
    """A searchable graph artifact mapped back to one memory document."""

    entry_key: str
    source_memory_id: int
    session_id: str | None
    persona_id: str | None
    entry_type: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    node_keys: list[str] = field(default_factory=list)
    relation_type: str | None = None


@dataclass(slots=True)
class ExtractedGraph:
    """Structured graph snapshot extracted from one memory document."""

    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[GraphEdge] = field(default_factory=list)
    entries: list[GraphEntry] = field(default_factory=list)


__all__ = ["GraphNode", "GraphEdge", "GraphEntry", "ExtractedGraph"]
