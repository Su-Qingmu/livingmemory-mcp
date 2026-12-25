"""LivingMemory standalone memory service (M1 skeleton).

This package holds the service-side code that is extracted from the AstrBot
plugin (copy-on-extract, never moved).  At M1-freeze time only the frozen port
contract exists here:

* `livingmemory.ports` - the eight frozen ports + DTOs + error taxonomy.

Implementations arrive under `livingmemory.storage` (W1) and
`livingmemory.core` (W2, gated on the port freeze).
"""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "0.1.0.dev0"
