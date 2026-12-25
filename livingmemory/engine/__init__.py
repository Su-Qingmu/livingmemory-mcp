"""Engine layer: the upstream memory algorithms re-homed on the frozen ports.

W2 (ADR-025) splits the engine into three parts:

* ``livingmemory.engine.retrieval`` - upstream ``core/retrieval``
  (BM25 / vector route / RRF fusion / hybrid scoring).
* ``livingmemory.engine.write`` - upstream ``core/managers/memory_engine_crud.py`
  write path (add / update / supersede / archive / forget).
* ``livingmemory.engine.search`` - upstream ``core/managers/memory_engine_queries.py`
  read path (search / get / list / stats).

The layer must not import `sqlite3` / `aiosqlite` / `faiss` (ADR-022 gate 2):
every persistence call goes through the ports in ``livingmemory.ports``.
Algorithms and their parameters are copied from upstream unchanged; only the
host seams (logger, SQLite access, AstrBot vectors) are replaced.
"""
