"""Standalone storage package (W1): SQLite DocumentStore implementation."""

from __future__ import annotations

from .document_store import SQLiteDocumentStore, create_document_store

__all__ = ["SQLiteDocumentStore", "create_document_store"]
