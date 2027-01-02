"""Standalone brand mark (own placeholder logo, P0).

The upstream plugin's logo and cover art belong to the upstream author
and are not used by the standalone UI.  This is an original geometric
placeholder drawn for this fork: three memory nodes linked inside a
rounded square.  The same artwork ships as
``docs/standalone/assets/livingmemory-mcp-logo.svg`` for the README;
keep the two in sync.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import urllib.parse

LOGO_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64' "
    "role='img' aria-label='LivingMemory MCP'>"
    "<rect x='4' y='4' width='56' height='56' rx='14' fill='#1f6f5b'/>"
    "<g stroke='#ffffff' stroke-width='3' stroke-linecap='round'>"
    "<line x1='22' y1='42' x2='32' y2='24'/>"
    "<line x1='32' y1='24' x2='44' y2='40'/>"
    "<line x1='22' y1='42' x2='44' y2='40'/></g>"
    "<g fill='#ffffff'><circle cx='32' cy='24' r='5'/>"
    "<circle cx='22' cy='42' r='5'/><circle cx='44' cy='40' r='5'/></g>"
    "</svg>"
)

FAVICON_LINK = (
    "<link rel='icon' type='image/svg+xml' href=\"data:image/svg+xml,"
    + urllib.parse.quote(LOGO_SVG, safe="")
    + '">'
)


def logo_img(size: int = 28) -> str:
    """Inline logo <img> (data URI; no external asset request)."""
    return (
        "<img alt='LivingMemory MCP' width='"
        + str(int(size))
        + "' height='"
        + str(int(size))
        + "' style='vertical-align:-6px;margin-right:.4rem' "
        + 'src="data:image/svg+xml,'
        + urllib.parse.quote(LOGO_SVG, safe="")
        + '">'
    )
