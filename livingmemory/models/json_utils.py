"""Small helpers for safely reading JSON blobs persisted in metadata columns.

Port of upstream ``core/utils/json_utils.py`` (W2b1).
"""

from __future__ import annotations

import json
from typing import Any


def safe_json_dict(value: Any) -> dict[str, Any]:
    """Parse a persisted metadata/payload blob into a dict, tolerating junk.

    Accepts dicts as-is and JSON strings; legacy/corrupt values (None, blanks,
    non-dict JSON, invalid JSON, arbitrary objects) collapse to an empty dict.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


__all__ = ["safe_json_dict"]
