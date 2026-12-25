"""Legacy-to-standalone migration toolkit (M1 batch 1, W1).

Layout:
* legacy_reader       - read-only access + introspection of the legacy DB;
* documents_importer  - row conversion (metadata promotion + dual temporal)
                        and port-based import (upsert_many / update_fields);
* verify              - reconciliation (counts, checksum, sample diff, chain);
* staging             - optional lossless JSONL snapshot for audit/resume;
* cli                 - argument parsing and the structured JSON report.

Hard guarantees:
* the source database is opened READ-ONLY (mode=ro URI + query_only=ON);
* every write to the new database goes through livingmemory.ports.DocumentStore;
* dry-run performs zero writes (the target file is never created);
* failed rows are individually reported; resume is idempotent by doc_id.
"""
