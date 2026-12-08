# -*- coding: utf-8 -*-
"""dyf.cmd —— 指令中枢：`/help` 列出所有可用斜杠指令，并在启动时查重名。

为什么要有它：MaiBot 的 `/pm cmd` 能列指令，但那是管理命令、面向调试；
聊天里给普通用户看的目录需要一个轻量入口。

指令名是全插件共享的：两个插件注册同一个名字不会报错，
`component_query` 只会取第一个命中的，另一个静默失效。
所以这里在加载时把 plugins 目录扫一遍，重名直接写日志警告。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0.0"

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

# 第三方插件的 @Command 没写 description 时的兜底说明：插件目录/命令 = 说明
BUILTIN_LABELS = {
    "internetsb_maizone/sendfeed": "发一条说说（/sendfeed 主题）",
    "internetsb_maizone/readfeed": "读某人的空间动态（/readfeed 昵称）",
    "github_FleetingEternity-qyt_qq-like/qq_like": "给 QQ 名片点赞",
}

# pattern 写成模块常量的（如 pattern=COMMAND_PATTERN），源码里抓不到触发词，这里补
BUILTIN_TRIGGERS = {
    "github_FleetingEternity-qyt_qq-like/qq_like": "/赞我 /赞 /点赞 /zan",
}
_SKIP_DIRS = {"__pycache__", "_retired", "plugins_disabled", ".update_backups", "data"}


def _triggers(args: str) -> str:
    """从 pattern 里抠出真正的触发词，比组件名有用。

    Command("qq_like", pattern=r"/(?:点赞|赞|zan)")  →  "/点赞 /赞 /zan"
    """
    match = re.search(r'pattern\s*=\s*r?["\'](.*?)["\']', args)
    if not match:
        return ""
    pattern = match.group(1)
    body = re.search(r"\^\(\?:([^)]+)\)", pattern)
    if body:
        parts = [part.strip() for part in body.group(1).split("|") if part.strip()]
        parts = [part for part in parts if re.fullmatch(r"[\w\u4e00-\u9fa5-]+", part)]
        if parts:
            return " ".join(f"/{part}" for part in parts)
    literal = re.match(r"\^/[\w\u4e00-\u9fa5-]+", pattern)
    if literal:
        return literal.group(0)[1:]
    return ""


def _parse_commands(path: Path) -> list[tuple[str, str, str]]:
    """从插件源码里抠出 @Command 的名字和说明。

    只做展示用，解析失败就当没有——不能影响插件本身能不能加载。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return []

    spans = [(m.start(), m.end()) for m in re.finditer(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'', text)]

    def in_doc(pos: int) -> bool:
        return any(begin < pos < end for begin, end in spans)

    found: list[tuple[str, str, str]] = []
    for match in re.finditer(r"@Command\(", text):
        if in_doc(match.start()):
            continue
        start = match.end()
        depth = 1
        i = start
        while i < len(text) and depth:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
            i += 1
        args = text[start : i - 1]
        name = re.search(r'"([^"]+)"', args)
        if not name:
            continue
        desc = re.search(r'description\s*=\s*"([^"]*)"', args)
        text_desc = desc.group(1) if desc else ""
        if not text_desc:
            doc = re.search(r'def\s+\w+\([^)]*\)[^:]*:\s*"""(.*?)"""', text[i:], re.S)
            if doc:
                text_desc = doc.group(1).strip().splitlines()[0].strip()
        found.append((name.group(1), text_desc, _triggers(args)))
    return found


def scan_plugin_commands() -> list[dict[str, Any]]:
    """扫 plugins 目录下所有插件的 @Command。"""
    rows: list[dict[str, Any]] = []
    if not PLUGIN_ROOT.is_dir():
        return rows
    for child in sorted(PLUGIN_ROOT.iterdir()):
        if not child.is_dir() or child.name in _SKIP_DIRS or child.name.startswith("."):
            continue
        source = child / "plugin.py"
        if not source.is_file():
            continue
        for name, desc, trig in _parse_commands(source):
            rows.append({"plugin": child.name, "name": name, "desc": desc, "triggers": trig})
    return rows


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default=CONFIG_SCHEMA_VERSION, description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class HelpSection(PluginConfigBase):
    __ui_label__ = "指令目录"

    title: str = Field(default="可用指令", description="列表标题")
    max_chars: int = Field(default=1800, description="单条消息最多多少字")
    show_plugin: bool = Field(default=True, description="每条后面标注来自哪个插件")
    labels: list[str] = Field(
        default_factory=list,
        description="补充说明，形如 internetsb_maizone/sendfeed=发说说；第三方插件没写说明时用",
    )
    exclude_plugins: list[str] = Field(
        default_factory=list, description="不列出来的插件目录名，逗号分隔也行"
    )
    allow_users: list[str] = Field(
        default_factory=list, description="允许使用 /help 的账号；留空=所有人"
    )


class Config(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    help: HelpSection = Field(default_factory=HelpSection)


class CmdPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}

    async def on_load(self) -> None:
        logger.info("[dyf.cmd] 已加载 v%s", PLUGIN_VERSION)
        self._check_conflicts()

    async def on_unload(self) -> None:
        logger.info("[dyf.cmd] 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._cfg = config_data or {}

    # ------------------------------------------------------------------ 配置
    def _section(self) -> dict[str, Any]:
        if self._cfg:
            return dict(self._cfg.get("help") or {})
        try:
            data = self.get_plugin_config_data()
        except Exception:  # noqa: BLE001
            return {}
        if isinstance(data, dict) and data:
            self._cfg = data
            return dict(data.get("help") or {})
        return {}

    def _allowed(self, user_id: str) -> bool:
        allow = [str(x).strip() for x in (self._section().get("allow_users") or []) if str(x).strip()]
        if not allow:
            return True
        uid = str(user_id or "").strip().split(":")[-1]
        return any(uid and uid == item.split(":")[-1] for item in allow)

    # ------------------------------------------------------------------ 查重
    def _check_conflicts(self) -> None:
        seen: dict[str, list[str]] = {}
        for row in scan_plugin_commands():
            seen.setdefault(row["name"], []).append(row["plugin"])
        dup = {name: owners for name, owners in seen.items() if len(owners) > 1}
        if dup:
            for name, owners in dup.items():
                logger.warning("[dyf.cmd] 指令重名 /%s：%s —— 只有先注册的会生效", name, "、".join(owners))
        else:
            logger.info("[dyf.cmd] 指令查重通过，共 %d 条", len(seen))

    # ------------------------------------------------------------------ /help
    def _build_help(self) -> str:
        sec = self._section()
        exclude = {str(x).strip() for x in (sec.get("exclude_plugins") or []) if str(x).strip()}
        labels = dict(BUILTIN_LABELS)
        for item in (sec.get("labels") or []):
            raw = str(item or "").strip()
            if "=" in raw:
                key, value = raw.split("=", 1)
                labels[key.strip()] = value.strip()

        rows = [r for r in scan_plugin_commands() if r["plugin"] not in exclude and r["plugin"] != "dyf_cmd"]
        for row in rows:
            key = f"{row['plugin']}/{row['name']}"
            # 说明以配置/内置表为准：第三方插件常把说明写成同一句，抓出来反而是错的
            row["desc"] = labels.get(key) or row["desc"]
            row["triggers"] = row["triggers"] or BUILTIN_TRIGGERS.get(key, "")
        rows.sort(key=lambda r: (r["plugin"], r["name"]))

        lines = [str(sec.get("title") or "可用指令"), ""]
        lines.append("/help  列出这份目录（本插件）")
        lines.append("/pm cmd  内置管理命令：按插件列出全部指令，可出图")
        if rows:
            lines.append("")
            for row in rows:
                desc = row["desc"] or "（没有写说明）"
                suffix = f"  —— {row['plugin']}" if sec.get("show_plugin", True) else ""
                head = row.get("triggers") or f"/{row['name']}"
                lines.append(f"{head}  {desc}{suffix}")
        else:
            lines.append("")
            lines.append("（没扫到其它插件的指令）")

        text = "\n".join(lines)
        limit = max(200, int(sec.get("max_chars") or 1800))
        if len(text) > limit:
            text = text[: limit - 20] + "\n…（列表过长已截断）"
        return text

    @Command(
        "groups",
        description="列出机器人见过的群名和群号",
        pattern=r"^/groups\s*$",
        aliases=["群", "群列表"],
    )
    async def handle_groups(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        user_id = str(kwargs.get("user_id") or "")
        if not self._allowed(user_id):
            msg = "你没有权限用 /groups。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return False, msg, 1
        platform = str(kwargs.get("platform") or "qq")
        try:
            result = await self.ctx.call_capability("chat.get_group_streams", platform=platform)
        except Exception as exc:  # noqa: BLE001
            msg = f"查群列表失败：{exc}"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return False, msg, 1
        streams = (result or {}).get("streams") or []
        rows = [
            f"{s.get('group_name') or '(无名)'}  {s.get('group_id')}"
            for s in streams
            if s.get("is_group_session", True)
        ]
        msg = "机器人见过的群：\n" + ("\n".join(rows) if rows else "（还没有群会话）")
        if stream_id:
            await self.ctx.send.text(msg, stream_id)
        return True, msg, 1

    @Command(
        "help",
        description="列出所有可用的斜杠指令",
        pattern=r"^/help\s*$",
        aliases=["指令", "cmd"],
    )
    async def handle_help(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        user_id = str(kwargs.get("user_id") or "")
        if not self._allowed(user_id):
            msg = "你没有权限用 /help。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return False, msg, 1
        text = self._build_help()
        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, text, 1


def create_plugin() -> MaiBotPlugin:
    return CmdPlugin()
