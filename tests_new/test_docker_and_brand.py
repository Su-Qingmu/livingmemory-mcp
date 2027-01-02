"""Dockerfile contract + standalone brand mark (P0).

The image itself is built where a docker CLI exists
(``scripts/verify_standalone_docker.py``); these tests pin the
Dockerfile contract and the own-logo rule on every CI run: no upstream
plugin tree or upstream logo/cover art in the standalone image/UI.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_verify_module():
    spec = importlib.util.spec_from_file_location(
        "verify_standalone_docker", ROOT / "scripts" / "verify_standalone_docker.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dockerfile_contract():
    module = _load_verify_module()
    spec = module.check_dockerfile(ROOT)
    assert spec["problems"] == []
    copied = [s for sources, _ in spec["copies"] for s in sources]
    assert "livingmemory/" in copied
    assert not any(s.rstrip("/").split("/")[0] in module.UPSTREAM_TREES for s in copied)


def test_assembled_image_tree_has_entrypoint_and_no_upstream(tmp_path):
    module = _load_verify_module()
    spec = module.check_dockerfile(ROOT)
    app = tmp_path / "app"
    app.mkdir()
    module.assemble_image_tree(spec, app, ROOT)
    assert (app / "livingmemory" / "mcp_server.py").is_file()
    assert (app / "LICENSE").is_file()
    assert (app / "NOTICE").is_file()
    for upstream in ("core", "storage", "pages", "main.py", "logo.png"):
        assert not (app / upstream).exists(), upstream


def test_standalone_ui_uses_own_logo_not_upstream_art():
    from livingmemory.brand import FAVICON_LINK, LOGO_SVG, logo_img
    from livingmemory.setup_page import render_form

    asset = ROOT / "docs" / "standalone" / "assets" / "livingmemory-mcp-logo.svg"
    assert asset.is_file()
    assert "#1f6f5b" in asset.read_text(encoding="utf-8")
    assert "#1f6f5b" in LOGO_SVG
    html = render_form("simple", {}, first=True)
    assert "data:image/svg+xml" in html
    assert "logo.png" not in html
    assert "cover-" not in html
    assert FAVICON_LINK.startswith("<link rel='icon'")
    assert "LivingMemory MCP" in logo_img()
    for source in ("livingmemory/dashboard.py", "livingmemory/setup_page.py"):
        text = (ROOT / source).read_text(encoding="utf-8")
        assert "logo.png" not in text
        assert "cover-" not in text
