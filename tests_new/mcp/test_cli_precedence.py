"""CLI > 环境变量 > 配置文件 > 默认值：服务端与 admin 解析一致性。

回归背景：服务端曾在 apply_to_env 后用 LM_DB_PATH 回写覆盖显式
--db，admin 不覆盖，导致镜像内 admin --db 别处建 token、服务端
读 /data 库 401。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from livingmemory import mcp_server
from livingmemory.config import ensure_config, load_config
from livingmemory.mcp_server import _build_parser, _resolve_db_path, main


@pytest.fixture(autouse=True)
def clean_lm_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """隔离 LM_* 环境与 cwd，并清理 apply_to_env 注入的变量。"""
    for key in list(os.environ):
        if key.startswith("LM_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    before = {k: v for k, v in os.environ.items() if k.startswith("LM_")}
    yield
    for key in list(os.environ):
        if key.startswith("LM_") and key not in before:
            del os.environ[key]


def _write_config(path: Path, values: dict) -> None:
    path.write_text(json.dumps(values), encoding="utf-8")


def _capture_server(monkeypatch: pytest.MonkeyPatch) -> dict:
    seen: dict = {}

    async def fake_stdio(db_path: str) -> None:
        seen["transport"] = "stdio"
        seen["db"] = db_path

    async def fake_http(db_path: str, host: str, port: int) -> None:
        seen["transport"] = "http"
        seen["db"] = db_path
        seen["host"] = host
        seen["port"] = port

    monkeypatch.setattr(mcp_server, "_run_stdio", fake_stdio)
    monkeypatch.setattr(mcp_server, "_run_http", fake_http)
    return seen


# -- _resolve_db_path 三来源优先级 ---------------------------------------


def test_resolve_db_path_precedence(tmp_path: Path) -> None:
    _write_config(tmp_path / "lm-config.json", {"mode": "simple", "db_path": "cfg.db"})
    env = {"LM_DB_PATH": "env.db"}
    assert _resolve_db_path("cli.db", env=env) == "cli.db"  # 显式 > 环境
    assert _resolve_db_path(None, env=env) == "env.db"  # 环境 > 配置
    assert _resolve_db_path(None, env={}) == "cfg.db"  # 配置 > 默认
    (tmp_path / "lm-config.json").unlink()
    assert _resolve_db_path(None, env={}) == "livingmemory.db"  # 默认


def test_parser_does_not_bake_env_into_db_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LM_DB_PATH", "env.db")
    # 未给 --db 时保持 None，来源在解析阶段判定，环境不冒充显式参数
    assert _build_parser().parse_args([]).db is None
    assert _build_parser().parse_args(["--db", "cli.db"]).db == "cli.db"
    assert (
        _build_parser().parse_args(["admin", "list", "--db", "sub.db"]).db == "sub.db"
    )
    assert (
        _build_parser().parse_args(["--db", "top.db", "admin", "list"]).db == "top.db"
    )


def test_top_level_mode_not_overwritten_by_setup_default() -> None:
    # 同类问题：setup 子命令 --mode 默认值曾抹掉顶层显式 --mode
    assert _build_parser().parse_args(["--mode", "geek", "setup"]).mode == "geek"
    assert _build_parser().parse_args(["setup", "--mode", "simple"]).mode == "simple"
    assert (
        _build_parser().parse_args(["--mode", "geek", "setup", "--mode", "simple"]).mode
        == "simple"
    )
    assert _build_parser().parse_args(["setup"]).mode is None


# -- 服务端与 admin 一致性 ------------------------------------------------


def test_server_and_admin_explicit_db_beats_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LM_DB_PATH", str(tmp_path / "env.db"))
    cli_db = str(tmp_path / "cli.db")
    seen = _capture_server(monkeypatch)
    assert main(["--db", cli_db]) == 0
    assert seen == {"transport": "stdio", "db": cli_db}
    # admin 同样认显式 --db（顶层与子命令两种写法），token 落同一库
    assert main(["--db", cli_db, "admin", "create-agent", "--agent-id", "a1"]) == 0
    assert main(["admin", "list", "--db", cli_db]) == 0
    assert Path(cli_db).exists()
    assert not (tmp_path / "env.db").exists()


def test_server_and_admin_env_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_db = str(tmp_path / "env.db")
    monkeypatch.setenv("LM_DB_PATH", env_db)
    seen = _capture_server(monkeypatch)
    assert main([]) == 0
    assert seen["db"] == env_db
    assert main(["admin", "create-agent", "--agent-id", "a1"]) == 0
    assert Path(env_db).exists()


def test_server_and_admin_config_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_db = str(tmp_path / "cfg.db")
    _write_config(
        tmp_path / "lm-config.json",
        {"mode": "simple", "db_path": cfg_db, "transport": "stdio"},
    )
    seen = _capture_server(monkeypatch)
    assert main([]) == 0
    assert seen["db"] == cfg_db
    assert main(["admin", "create-agent", "--agent-id", "a1"]) == 0
    assert Path(cfg_db).exists()
    assert not (tmp_path / "livingmemory.db").exists()


def test_server_and_admin_default_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 已有默认库 = 已有部署，不触发向导；两边都解析到默认库
    (tmp_path / "livingmemory.db").write_bytes(b"")
    seen = _capture_server(monkeypatch)
    assert main([]) == 0
    assert seen["db"] == "livingmemory.db"
    assert main(["admin", "create-agent", "--agent-id", "a1"]) == 0


def test_explicit_db_beats_config_db_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli_db = str(tmp_path / "cli.db")
    _write_config(
        tmp_path / "lm-config.json",
        {"mode": "simple", "db_path": str(tmp_path / "cfg.db"), "transport": "stdio"},
    )
    seen = _capture_server(monkeypatch)
    assert main(["--db", cli_db]) == 0
    assert seen["db"] == cli_db


# -- 其他 LM_* 与 CLI 参数同类覆盖 ---------------------------------------


def test_transport_host_port_cli_beats_env_beats_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli_db = str(tmp_path / "cli.db")
    _write_config(
        tmp_path / "lm-config.json",
        {
            "mode": "simple",
            "db_path": cli_db,
            "transport": "http",
            "host": "192.0.2.1",
            "port": 8001,
        },
    )
    seen = _capture_server(monkeypatch)
    # 配置文件层
    assert main(["--db", cli_db]) == 0
    assert seen == {
        "transport": "http",
        "db": cli_db,
        "host": "192.0.2.1",
        "port": 8001,
    }
    # 环境变量层压过配置文件
    monkeypatch.setenv("LM_HOST", "192.0.2.2")
    monkeypatch.setenv("LM_PORT", "8002")
    assert main(["--db", cli_db]) == 0
    assert seen["host"] == "192.0.2.2" and seen["port"] == 8002
    # 显式 CLI 压过环境变量
    monkeypatch.setenv("LM_TRANSPORT", "stdio")
    assert (
        main(
            [
                "--db",
                cli_db,
                "--transport",
                "http",
                "--host",
                "192.0.2.3",
                "--port",
                "8003",
            ]
        )
        == 0
    )
    assert seen == {
        "transport": "http",
        "db": cli_db,
        "host": "192.0.2.3",
        "port": 8003,
    }


def test_setup_mode_cli_beats_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LM_MODE", "simple")
    db = str(tmp_path / "m.db")
    assert main(["--mode", "geek", "--db", db, "setup", "--non-interactive"]) == 0
    assert load_config(tmp_path / "lm-config.json")["mode"] == "geek"


def test_first_run_config_records_cli_over_env(tmp_path: Path) -> None:
    db = str(tmp_path / "cli.db")
    path = ensure_config(
        db,
        mode="simple",
        interactive=False,
        env={
            "LM_DB_PATH": str(tmp_path / "env.db"),
            "LM_TRANSPORT": "stdio",
            "LM_PORT": "8002",
        },
        cli={"db_path": db, "transport": "http", "port": 8003},
        out=lambda _: None,
    )
    assert path is not None
    cfg = load_config(path)
    assert cfg["db_path"] == db
    assert cfg["transport"] == "http"
    assert cfg["port"] == 8003


def test_config_show_marks_cli_db_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("LM_DB_PATH", str(tmp_path / "env.db"))
    cli_db = str(tmp_path / "cli.db")
    _write_config(tmp_path / "lm-config.json", {"mode": "simple", "db_path": cli_db})
    assert main(["--db", cli_db, "config", "show"]) == 0
    out = capsys.readouterr().out
    assert f"(db_path) = {cli_db!r} [命令行]" in out
