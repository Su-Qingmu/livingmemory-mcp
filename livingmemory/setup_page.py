"""Dashboard 首次引导页与设置页（简易/极客双模式）。

GET /setup 首次模式选择；GET /settings 按当前模式展示配置；
POST 提交写同一 lm-config.json（原子写+备份，危险参数需勾选确认）。
鉴权由外层 AuthMiddleware 负责；首次无配置时 mcp_server 对 /setup
放行（见 build_http_app），配置落盘后自动恢复鉴权。

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import parse_qs

from livingmemory.brand import FAVICON_LINK, logo_img
from livingmemory.config import (
    FIELDS,
    MODE_LABELS,
    ConfigError,
    config_path,
    dangerous_changes,
    load_config,
    resolve,
    save_config,
)

_STYLE = (
    "body{font-family:system-ui;max-width:760px;margin:2rem auto;padding:0 1rem}"
    ".danger{color:#b00020;font-weight:600}fieldset{margin:1rem 0}"
    "label{display:block;margin:.6rem 0}input,select{width:100%;padding:.4rem}"
    ".src{color:#666;font-size:.85em}"
)


def _esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def render_form(
    mode: str,
    values: dict[str, Any],
    *,
    first: bool,
    sources: dict[str, str] | None = None,
    error: str = "",
) -> str:
    fields = [f for f in FIELDS if mode == "geek" or f.simple]
    parts = [FAVICON_LINK, f"<style>{_STYLE}</style>"]
    parts.append(
        "<h1>" + logo_img() + ("LivingMemory 首次设置" if first else "设置") + "</h1>"
    )
    if error:
        parts.append(f"<p class='danger'>{_esc(error)}</p>")
    parts.append(
        "<p>模式："
        + " · ".join(
            f"<a href='?mode={m}'>{MODE_LABELS[m]}</a>"
            + ("（当前）" if m == mode else "")
            for m in ("simple", "geek")
        )
        + "</p><p>简易模式只显示必须项，其余用推荐默认值；"
        "极客模式显示全部。模式可随时切换，已填的值不会丢。</p>"
    )
    parts.append("<form method='post'>")
    parts.append(f"<input type='hidden' name='mode' value='{_esc(mode)}'>")
    group = None
    for f in fields:
        if f.group != group:
            if group is not None:
                parts.append("</fieldset>")
            group = f.group
            parts.append(f"<fieldset><legend>{_esc(group)}</legend>")
        val = values.get(f.key, f.default)
        if f.kind == "secret" and val:
            val = ""
            placeholder = "已设置，留空不改"
        else:
            placeholder = ""
        src = (
            f" <span class='src'>来源：{_esc(sources[f.key])}</span>"
            if sources and f.key in sources
            else ""
        )
        parts.append(f"<label>{_esc(f.label)}{src}")
        if f.help:
            parts.append(f"<br><span class='src'>{_esc(f.help)}</span>")
        if f.danger:
            parts.append(
                f"<br><span class='danger'>⚠ 重要参数：{_esc(f.danger)}</span>"
            )
        if f.kind == "choice":
            opts = "".join(
                f"<option value='{_esc(c)}'"
                f"{' selected' if str(val) == c else ''}>{_esc(c or '空')}</option>"
                for c in f.choices
            )
            parts.append(f"<select name='{_esc(f.key)}'>{opts}</select>")
        else:
            typ = "password" if f.kind == "secret" else "text"
            parts.append(
                f"<input type='{typ}' name='{_esc(f.key)}' "
                f"value='{_esc(val)}' placeholder='{_esc(placeholder)}'>"
            )
        parts.append("</label>")
    if group is not None:
        parts.append("</fieldset>")
    parts.append(
        "<label><input type='checkbox' name='confirm_danger' value='1' "
        "style='width:auto'> 我已确认上述⚠重要参数的改动</label>"
    )
    parts.append("<button type='submit'>保存</button></form>")
    return "".join(parts)


class SetupApp:
    """ASGI app: GET/POST /setup 与 /settings（相对路径）。"""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path

    def handle(
        self, method: str, path: str, query: str = "", body: bytes = b""
    ) -> tuple[int, str]:
        path = "/" + path.strip("/")
        params = {k: v[0] for k, v in parse_qs(query).items()}
        cfg_path = config_path(self.db_path)
        first = not cfg_path.exists()
        try:
            current = load_config(cfg_path)
        except ConfigError as exc:
            return 500, f"<style>{_STYLE}</style><p class='danger'>{_esc(exc)}</p>"
        if method.upper() == "POST":
            form = {
                k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()
            }
            mode = form.get("mode", current.get("mode", "simple"))
            new = dict(current)
            new["mode"] = mode
            for f in FIELDS:
                if f.key in form:
                    if f.kind == "secret" and form[f.key] == "" and current.get(f.key):
                        continue
                    new[f.key] = form[f.key]
            changes = dangerous_changes(current, new)
            if changes and form.get("confirm_danger") != "1":
                names = "、".join(f.label for f, _, _ in changes)
                return 400, render_form(
                    mode,
                    new,
                    first=first,
                    error=f"重要参数已改动（{names}），请勾选确认后再保存。",
                )
            try:
                saved = save_config(cfg_path, new)
            except ConfigError as exc:
                return 400, render_form(mode, new, first=first, error=str(exc))
            return 200, (
                f"<style>{_STYLE}</style><h1>已保存</h1>"
                f"<p>{MODE_LABELS[saved['mode']]}，配置在 {_esc(cfg_path)}，"
                "旧配置已备份 .bak。重启服务后生效。</p>"
            )
        mode = params.get("mode") or current.get("mode", "simple")
        if mode not in MODE_LABELS:
            mode = "simple"
        resolved = resolve(self.db_path)
        values = {k: v["value"] for k, v in resolved.items()}
        values.update({k: v for k, v in current.items() if k in values})
        sources = {k: v["source"] for k, v in resolved.items()}
        return 200, render_form(mode, values, first=first, sources=sources)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            return
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        status, text = self.handle(
            scope.get("method", "GET"),
            scope.get("path", "/"),
            scope.get("query_string", b"").decode("latin-1"),
            body,
        )
        payload = text.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(payload)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})
