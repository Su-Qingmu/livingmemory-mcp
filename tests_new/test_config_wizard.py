"""简易/极客双模式向导与配置测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from livingmemory.config import (
    ConfigError,
    config_path,
    ensure_config,
    is_first_run,
    load_config,
    resolve,
    run_wizard,
    save_config,
)
from livingmemory.mcp_server import main
from livingmemory.setup_page import SetupApp


def test_simple_wizard_only_essential(tmp_path: Path) -> None:
    answers = iter(["1", "", "", "", "", "", ""])
    values = run_wizard(
        ask=lambda _: next(answers), confirm=lambda _: True, out=lambda _: None
    )
    assert values["mode"] == "simple"
    assert values["transport"] == "stdio"
    assert "embedding_model" not in values  # 极客项不问
    assert "rate_read_per_min" not in values


def test_geek_wizard_full(tmp_path: Path) -> None:
    values = run_wizard("geek", preset={}, out=lambda _: None)
    assert values["mode"] == "geek"
    assert "embedding_model" in values and "log_level" in values


def test_noninteractive_env_preset(tmp_path: Path) -> None:
    db = str(tmp_path / "m.db")
    path = ensure_config(
        db,
        mode="geek",
        interactive=False,
        env={"LM_MODE": "geek", "LM_PORT": "9001"},
        out=lambda _: None,
    )
    assert path is not None and path.exists()
    cfg = load_config(path)
    assert cfg["mode"] == "geek" and cfg["port"] == 9001 and cfg["db_path"] == db


def test_first_run_detection_and_backward_compat(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    assert is_first_run(str(db), env={})
    db.write_bytes(b"x")  # 已有部署
    assert not is_first_run(str(db), env={})
    assert ensure_config(str(db), interactive=False, env={}, out=lambda _: None) is None
    assert not config_path(str(db), {}).exists()
    # 环境变量已设也不强制向导
    assert not is_first_run(str(tmp_path / "new.db"), env={"LM_PORT": "1"})


def test_mode_switch_keeps_values(tmp_path: Path) -> None:
    db = str(tmp_path / "m.db")
    ensure_config(db, mode="simple", interactive=False, env={}, out=lambda _: None)
    assert main(["--db", db, "config", "set", "port", "9100"]) == 0
    assert main(["--db", db, "config", "mode", "geek"]) == 0
    cfg = load_config(config_path(db, {}))
    assert cfg["mode"] == "geek" and cfg["port"] == 9100
    assert main(["--db", db, "config", "mode", "simple"]) == 0
    assert load_config(config_path(db, {}))["port"] == 9100


def test_dangerous_set_requires_yes(tmp_path: Path) -> None:
    db = str(tmp_path / "m.db")
    ensure_config(db, interactive=False, env={}, out=lambda _: None)
    assert main(["--db", db, "config", "set", "embedding_model", "x"]) == 2
    assert main(["--db", db, "config", "set", "embedding_model", "x", "--yes"]) == 0
    # 备份存在
    assert Path(str(config_path(db, {})) + ".bak").exists()


def test_bad_config_chinese_error(tmp_path: Path) -> None:
    path = tmp_path / "lm-config.json"
    path.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ConfigError, match="配置文件损坏"):
        load_config(path)
    with pytest.raises(ConfigError, match="端口"):
        save_config(path, {"mode": "simple", "port": 99999})
    with pytest.raises(ConfigError, match="未知项"):
        path.write_text(json.dumps({"nope": 1}), encoding="utf-8")
        load_config(path)


def test_resolve_source_precedence(tmp_path: Path) -> None:
    db = str(tmp_path / "m.db")
    save_config(config_path(db, {}), {"mode": "simple", "port": 8001})
    r = resolve(db, env={"LM_PORT": "8002"})
    assert r["port"] == {"value": "8002", "source": "环境变量 LM_PORT"}
    r = resolve(db, env={}, cli={"port": 8003})
    assert r["port"]["source"] == "命令行"
    r = resolve(db, env={})
    assert r["port"]["source"] == "配置文件"


def test_setup_page_first_and_settings(tmp_path: Path) -> None:
    db = str(tmp_path / "m.db")
    app = SetupApp(db)
    status, body = app.handle("GET", "/setup")
    assert status == 200 and "简易模式" in body and "极客模式" in body
    # 简易页不含极客项
    assert "rate_read_per_min" not in body
    status, body = app.handle("GET", "/setup", "mode=geek")
    assert "rate_read_per_min" in body and "⚠" in body
    # 危险改动未确认拒绝
    status, body = app.handle(
        "POST", "/setup", body=b"mode=simple&db_path=/tmp/x.db&transport=stdio"
    )
    assert status == 400 and "重要参数" in body
    status, body = app.handle(
        "POST",
        "/setup",
        body=b"mode=simple&db_path="
        + db.encode()
        + b"&transport=stdio&confirm_danger=1",
    )
    assert status == 200 and "已保存" in body
    assert load_config(config_path(db, {}))["mode"] == "simple"
