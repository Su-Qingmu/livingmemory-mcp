"""首次安装向导与双模式配置（简易 / 极客）。

配置文件 ``lm-config.json``（``LM_CONFIG`` 指定，或与数据库同目录）。
优先级：CLI 参数 > 环境变量 > 配置文件 > 默认值；``config show``
逐项标明来源。已有部署（数据库已存在或任一 ``LM_*`` 环境变量已设）
不强制进入向导（向后兼容）。

危险参数（改动需二次确认，界面标红提醒）：
数据库路径、embedding 模型/维度（变更使已有向量索引失效）、
限流过低、总结每日上限为 0。写配置原子化并备份旧配置为 ``.bak``；
校验失败给出中文错误与修复建议，绝不静默写坏配置。

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODES = ("simple", "geek")
MODE_LABELS = {"simple": "简易模式", "geek": "极客模式"}


@dataclass(frozen=True)
class Field:
    key: str
    env: str
    label: str
    group: str
    default: Any
    kind: str = "str"  # str|int|float|bool|choice|secret
    choices: tuple[str, ...] = ()
    simple: bool = False  # 简易模式展示
    danger: str = ""  # 非空 = 危险参数，值为提醒文案
    help: str = ""


FIELDS: tuple[Field, ...] = (
    Field(
        "db_path",
        "LM_DB_PATH",
        "数据库路径",
        "基础",
        "livingmemory.db",
        simple=True,
        danger="改路径等于换一个记忆库，旧数据不会自动迁移",
        help="记忆数据存放位置，建议放固定目录并定期备份",
    ),
    Field(
        "transport",
        "LM_TRANSPORT",
        "传输方式",
        "基础",
        "stdio",
        kind="choice",
        choices=("stdio", "http"),
        simple=True,
        help="stdio=本地单机接入；http=网络服务（需 token）",
    ),
    Field(
        "host",
        "LM_HOST",
        "HTTP 监听地址",
        "基础",
        "127.0.0.1",
        simple=True,
        danger="改成 0.0.0.0 会暴露到局域网/公网，务必先设好 token",
        help="仅 HTTP 模式生效",
    ),
    Field("port", "LM_PORT", "HTTP 端口", "基础", 8000, kind="int", simple=True),
    Field(
        "audit_log",
        "LM_AUDIT_LOG",
        "审计日志路径",
        "基础",
        "",
        help="空=数据库同目录 .audit.jsonl",
    ),
    Field(
        "embedding_provider",
        "LM_EMBEDDING_PROVIDER",
        "向量检索",
        "向量",
        "",
        kind="choice",
        choices=("", "openai-compatible", "hashing"),
        simple=True,
        help="空=关闭向量路，只用 BM25+图谱（推荐新手）",
    ),
    Field(
        "embedding_base_url", "LM_EMBEDDING_BASE_URL", "Embedding 接口地址", "向量", ""
    ),
    Field(
        "embedding_api_key",
        "LM_EMBEDDING_API_KEY",
        "Embedding API Key",
        "向量",
        "",
        kind="secret",
    ),
    Field(
        "embedding_model",
        "LM_EMBEDDING_MODEL",
        "Embedding 模型",
        "向量",
        "",
        danger="换模型后已有向量索引全部失效，需重建索引",
    ),
    Field(
        "embedding_dim",
        "LM_EMBEDDING_DIM",
        "Embedding 维度",
        "向量",
        0,
        kind="int",
        danger="维度与模型不一致会导致向量路报错/索引失效",
    ),
    Field(
        "embedding_timeout",
        "LM_EMBEDDING_TIMEOUT",
        "Embedding 超时(秒)",
        "向量",
        30.0,
        kind="float",
    ),
    Field(
        "embedding_query_prefix",
        "LM_EMBEDDING_QUERY_PREFIX",
        "Embedding 查询前缀",
        "向量",
        "",
    ),
    Field(
        "summary_base_url",
        "LM_SUMMARY_BASE_URL",
        "总结模型接口地址",
        "自动摄入",
        "",
        simple=True,
        help="空=关闭自动摄入总结（推荐新手先关）",
    ),
    Field(
        "summary_api_key",
        "LM_SUMMARY_API_KEY",
        "总结模型 API Key",
        "自动摄入",
        "",
        kind="secret",
    ),
    Field("summary_model", "LM_SUMMARY_MODEL", "总结模型", "自动摄入", ""),
    Field(
        "summary_timeout",
        "LM_SUMMARY_TIMEOUT",
        "总结超时(秒)",
        "自动摄入",
        60.0,
        kind="float",
    ),
    Field(
        "summary_daily_limit",
        "LM_SUMMARY_DAILY_LIMIT",
        "总结每日上限",
        "自动摄入",
        -1,
        kind="int",
        danger="设为 0 会完全停掉自动摄入；-1=不限（注意 API 费用）",
    ),
    Field(
        "rate_read_per_min",
        "LM_RATE_READ_PER_MIN",
        "读限流(次/分/token)",
        "身份权限",
        60,
        kind="int",
        danger="过低会导致正常调用被 429 拒绝",
    ),
    Field(
        "rate_write_per_min",
        "LM_RATE_WRITE_PER_MIN",
        "写限流(次/分/token)",
        "身份权限",
        20,
        kind="int",
        danger="过低会导致正常写入被 429 拒绝",
    ),
    Field(
        "multi_agent_enabled",
        "LM_MULTI_AGENT",
        "多 Agent 记忆互联(beta)",
        "多Agent互联",
        "",
        kind="choice",
        choices=("", "1"),
        simple=True,
        help="1=开启域/敏感级/跨域投影边界；空=关闭（单 Agent 旧行为）",
    ),
    Field(
        "multi_agent_template",
        "LM_MULTI_AGENT_TEMPLATE",
        "互联策略模板",
        "多Agent互联",
        "code-pair-chat-isolated",
        kind="choice",
        choices=("code-pair-chat-isolated", "strict-isolation", "open-shared"),
        simple=True,
        help="新建 agent 时的默认 grants 模板；极客模式可逐项改 grants",
        danger="改模板只影响之后新建的 agent，不会回收已有 grants",
    ),
    Field(
        "cross_domain_audit",
        "LM_CROSS_DOMAIN_AUDIT",
        "跨域调取审计",
        "多Agent互联",
        "1",
        kind="choice",
        choices=("1", "0"),
        help="1=记录跨域调取（谁/何时/哪条/投影或原文），Dashboard 可查",
    ),
    Field(
        "log_level",
        "LM_LOG_LEVEL",
        "日志级别",
        "日志",
        "info",
        kind="choice",
        choices=("debug", "info", "warning", "error"),
    ),
)
FIELD_BY_KEY = {f.key: f for f in FIELDS}


class ConfigError(ValueError):
    """配置校验失败，消息为可懂中文 + 修复建议。"""


def config_path(db_path: str | None = None, env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if env.get("LM_CONFIG"):
        return Path(env["LM_CONFIG"])
    db = db_path or env.get("LM_DB_PATH", "livingmemory.db")
    return Path(db).expanduser().resolve().parent / "lm-config.json"


def is_first_run(db_path: str | None = None, env: dict[str, str] | None = None) -> bool:
    """无配置文件、数据库不存在、且无 LM_* 环境变量 = 首次安装。"""
    env = os.environ if env is None else env
    if config_path(db_path, env).exists():
        return False
    db = db_path or env.get("LM_DB_PATH", "livingmemory.db")
    if db != ":memory:" and Path(db).exists():
        return False
    return not any(
        k.startswith("LM_") and k not in ("LM_MODE", "LM_CONFIG") for k in env
    )


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(
            f"配置文件损坏：{path}（{exc}）。修复：检查 JSON 语法，"
            f"或删除该文件重新运行安装向导；旧备份在 {path}.bak"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件格式错误：{path} 顶层必须是对象。")
    unknown = set(data) - set(FIELD_BY_KEY) - {"mode", "version"}
    if unknown:
        raise ConfigError(
            f"配置文件含未知项：{', '.join(sorted(unknown))}。"
            "修复：删除未知项，或用 config show 查看合法项。"
        )
    return data


def validate(values: dict[str, Any]) -> dict[str, Any]:
    """校验并归一化，失败抛中文 ConfigError。"""
    out: dict[str, Any] = {}
    mode = values.get("mode", "simple")
    if mode not in MODES:
        raise ConfigError(f"模式只能是 simple（简易）或 geek（极客），收到 {mode!r}。")
    out["mode"] = mode
    for f in FIELDS:
        if f.key not in values:
            continue
        v = values[f.key]
        try:
            if f.kind == "int":
                v = int(v)
            elif f.kind == "float":
                v = float(v)
            elif f.kind == "bool":
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes")
            else:
                v = "" if v is None else str(v)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"「{f.label}」需要{'整数' if f.kind == 'int' else '数字'}，"
                f"收到 {values[f.key]!r}。修复：改回数字，如 {f.default}。"
            ) from exc
        if f.kind == "choice" and v not in f.choices:
            raise ConfigError(
                f"「{f.label}」只能选 {'/'.join(c or '空' for c in f.choices)}，"
                f"收到 {v!r}。"
            )
        out[f.key] = v
    if out.get("port") is not None and not (1 <= out["port"] <= 65535):
        raise ConfigError(
            f"端口必须在 1-65535 之间，收到 {out['port']}。修复：如 8000。"
        )
    for k in ("rate_read_per_min", "rate_write_per_min"):
        if out.get(k) is not None and out[k] < 1:
            raise ConfigError(f"「{FIELD_BY_KEY[k].label}」至少为 1，收到 {out[k]}。")
    if out.get("embedding_dim") is not None and out["embedding_dim"] < 0:
        raise ConfigError("Embedding 维度不能为负数，0=自动。")
    if out.get("db_path") == "":
        raise ConfigError("数据库路径不能为空。修复：如 livingmemory.db。")
    return out


def save_config(path: Path, values: dict[str, Any]) -> dict[str, Any]:
    """校验后原子写，旧配置备份 .bak。"""
    clean = validate(values)
    clean["version"] = 1
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return clean


def resolve(
    db_path: str | None = None,
    env: dict[str, str] | None = None,
    cli: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """逐项解析值与来源：cli > env > config > default。"""
    env = os.environ if env is None else env
    path = config_path(db_path, env)
    file_cfg = load_config(path)
    result: dict[str, dict[str, Any]] = {}
    for f in FIELDS:
        if cli and cli.get(f.key) is not None:
            result[f.key] = {"value": cli[f.key], "source": "命令行"}
        elif env.get(f.env):
            result[f.key] = {"value": env[f.env], "source": f"环境变量 {f.env}"}
        elif f.key in file_cfg:
            result[f.key] = {"value": file_cfg[f.key], "source": "配置文件"}
        else:
            result[f.key] = {"value": f.default, "source": "默认值"}
    result["mode"] = {
        "value": file_cfg.get("mode", "simple"),
        "source": "配置文件" if "mode" in file_cfg else "默认值",
    }
    result["_config_path"] = {"value": str(path), "source": "-"}
    return result


def apply_to_env(
    resolved: dict[str, dict[str, Any]], env: dict[str, str] | None = None
) -> None:
    """把配置文件值注入环境（不覆盖已有环境变量），供 from_env 读取。"""
    target = os.environ if env is None else env
    for f in FIELDS:
        item = resolved.get(f.key)
        if item and item["source"] == "配置文件" and f.env not in target:
            v = item["value"]
            if v not in ("", None, 0, -1):
                target[f.env] = str(v)


def dangerous_changes(
    old: dict[str, Any], new: dict[str, Any]
) -> list[tuple[Field, Any, Any]]:
    changes = []
    for f in FIELDS:
        if f.danger and f.key in new and old.get(f.key, f.default) != new[f.key]:
            # 首次写入默认值不算危险改动
            if old.get(f.key) is None and new[f.key] == f.default:
                continue
            changes.append((f, old.get(f.key, f.default), new[f.key]))
    return changes


# -- 安装向导 ---------------------------------------------------------------

Ask = Callable[[str], str]


def _ask(ask: Ask, prompt: str, default: Any) -> str:
    raw = ask(f"{prompt} [{default}]: ").strip()
    return raw or str(default)


def run_wizard(
    mode: str | None = None,
    *,
    ask: Ask | None = None,
    preset: dict[str, Any] | None = None,
    confirm: Callable[[str], bool] | None = None,
    out: Callable[[str], None] = print,
) -> dict[str, Any]:
    """交互向导。preset 非空时非交互（脚本/测试/环境变量驱动）。"""
    preset = dict(preset or {})
    interactive = ask is not None
    if mode is None:
        mode = preset.pop("mode", None)
    if mode is None and interactive:
        out("欢迎使用 LivingMemory MCP。请选择模式：")
        out("  1) 简易模式（推荐新手）：只配必须项，其余用推荐默认值")
        out("  2) 极客模式：全部配置项分组展示")
        choice = _ask(ask, "输入 1 或 2", "1")  # type: ignore[arg-type]
        mode = "geek" if choice in ("2", "geek") else "simple"
    mode = mode or "simple"
    if mode not in MODES:
        raise ConfigError(f"模式只能是 simple 或 geek，收到 {mode!r}。")

    values: dict[str, Any] = {"mode": mode}
    fields = [f for f in FIELDS if mode == "geek" or f.simple]
    group = None
    for f in fields:
        if f.key in preset and not interactive:
            values[f.key] = preset[f.key]
            continue
        if not interactive:
            values[f.key] = f.default
            continue
        if f.group != group:
            group = f.group
            out(f"\n[{group}]")
        if f.help:
            out(f"  {f.label}：{f.help}")
        if f.danger:
            out(f"  ⚠ 重要参数：{f.danger}")
        default = preset.get(f.key, f.default)
        shown = default if default != "" else "空"
        values[f.key] = _ask(ask, f.label, shown)  # type: ignore[arg-type]
        if values[f.key] == "空":
            values[f.key] = ""
    # 简易模式的非展示项保留默认（不写文件，后续切极客不丢）
    clean = validate(values)
    if interactive and confirm is not None:
        for f, old, new in dangerous_changes({}, clean):
            if not confirm(f"⚠ 「{f.label}」设为 {new!r}：{f.danger}。确认吗？"):
                raise ConfigError(f"已取消：{f.label} 未确认。重新运行向导即可。")
    return clean


def noninteractive_preset(env: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    preset: dict[str, Any] = {}
    if env.get("LM_MODE"):
        preset["mode"] = env["LM_MODE"]
    for f in FIELDS:
        if env.get(f.env):
            preset[f.key] = env[f.env]
    return preset


def ensure_config(
    db_path: str | None = None,
    *,
    mode: str | None = None,
    interactive: bool | None = None,
    env: dict[str, str] | None = None,
    ask: Ask | None = None,
    confirm: Callable[[str], bool] | None = None,
    out: Callable[[str], None] = print,
    cli: dict[str, Any] | None = None,
) -> Path | None:
    """首次运行则跑向导落配置；已有部署返回 None 不打扰。

    ``cli`` 为显式命令行参数，优先级高于环境变量预设，首次落盘的
    配置应记录显式值而不是被环境变量覆盖。
    """
    env = os.environ if env is None else env
    if config_path(db_path, env).exists():
        return None
    if not is_first_run(db_path, env) and mode is None:
        return None
    if interactive is None:
        interactive = sys.stdin.isatty()
    path = config_path(db_path, env)
    preset = noninteractive_preset(env)
    if db_path:
        preset["db_path"] = db_path
    if cli:
        preset.update({k: v for k, v in cli.items() if v is not None})
    if interactive:
        values = run_wizard(
            mode, ask=ask or input, preset=preset, confirm=confirm or _confirm, out=out
        )
    else:
        values = run_wizard(mode, preset=preset, out=out)
    save_config(path, values)
    out(
        f"配置已保存到 {path}（{MODE_LABELS[values['mode']]}，"
        "后续可用 config 子命令或 Dashboard 设置页更改）"
    )
    return path


def _confirm(prompt: str) -> bool:
    return input(f"{prompt} [y/N]: ").strip().lower() in ("y", "yes")
