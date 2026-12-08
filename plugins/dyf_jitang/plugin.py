# -*- coding: utf-8 -*-
"""dyf.jitang —— 给 Planner 一个取鸡汤的工具。

群聊里用「一言」（hitokoto，文气、适合群里），私聊和说说用「毒鸡汤」（够冲）。
只负责取句子；发到哪里由调用方决定（cross_chat_send 发群、send_feed 发说说）。

去重：记住最近 N 条，重复就再取，最多重试几次；两次都撞上就返回重复的那条，
不因为去重把功能卡死。
"""

from __future__ import annotations

import json
import logging
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import ToolParamType, ToolParameterInfo

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0.0"

DUJITANG_API = "https://v2.xxapi.cn/api/dujitang"
YIYAN_API = "https://v1.hitokoto.cn/?c=d&c=i&c=k&encode=json"

FALLBACK = {
    "dujitang": "今天也不太行，但先把今天过完。",
    "yiyan": "愿你走出半生，归来仍是少年。",
}


def _http_json(url: str, timeout: int = 8) -> dict[str, Any]:
    """直连请求（本机可能挂着代理，这些 API 不需要走代理）。"""
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def fetch_dujitang() -> str:
    try:
        payload = _http_json(DUJITANG_API)
        return str(payload.get("data") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[dyf.jitang] 毒鸡汤接口失败：%s", exc)
        return ""


def fetch_yiyan() -> str:
    try:
        payload = _http_json(YIYAN_API)
        text = str(payload.get("hitokoto") or "").strip()
        source = str(payload.get("from") or "").strip()
        if text and source:
            return f"{text}\n—— {source}"
        return text
    except Exception as exc:  # noqa: BLE001
        logger.warning("[dyf.jitang] 一言接口失败：%s", exc)
        return ""


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default="1.0.0", description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class JitangSection(PluginConfigBase):
    group_source: str = Field(default="yiyan", description="群聊默认来源：yiyan | dujitang")
    private_source: str = Field(default="dujitang", description="私聊/说说默认来源")
    dedup_size: int = Field(default=20, description="记住最近多少条")
    max_retry: int = Field(default=3, description="重复时最多重试次数")
    state_file: str = Field(default="", description="去重状态文件")


class Config(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    jitang: JitangSection = Field(default_factory=JitangSection)


class JitangPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}

    async def on_load(self) -> None:
        logger.info("[dyf.jitang] 已加载 v%s", PLUGIN_VERSION)

    async def on_unload(self) -> None:
        logger.info("[dyf.jitang] 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._cfg = config_data or {}

    # ---------------------------------------------------------------- 配置/状态
    def _section(self) -> dict[str, Any]:
        if self._cfg:
            return dict(self._cfg.get("jitang") or {})
        try:
            data = self.get_plugin_config_data()
        except Exception:  # noqa: BLE001
            return {}
        if isinstance(data, dict) and data:
            self._cfg = data
            return dict(data.get("jitang") or {})
        return {}

    def _state_file(self) -> Path:
        raw = str(self._section().get("state_file") or "").strip()
        if raw:
            return Path(raw)
        return Path.home() / ".dsh" / "jitang_recent.json"

    def _load_recent(self) -> list[str]:
        try:
            data = json.loads(self._state_file().read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(item) for item in data]
        except Exception:  # noqa: BLE001
            pass
        return []

    def _save_recent(self, text: str) -> None:
        size = max(5, int(self._section().get("dedup_size") or 20))
        recent = [item for item in self._load_recent() if item != text]
        recent.insert(0, text)
        try:
            path = self._state_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(recent[:size], ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dyf.jitang] 写去重状态失败：%s", exc)

    # -------------------------------------------------------------------- 取句
    def _pick_source(self, requested: str, kwargs: dict[str, Any]) -> str:
        want = (requested or "").strip().lower()
        if want in ("dujitang", "yiyan"):
            return want
        in_group = bool(str(kwargs.get("group_id") or "").strip())
        cfg = self._section()
        default = str(cfg.get("group_source" if in_group else "private_source") or "").strip().lower()
        return default if default in ("dujitang", "yiyan") else ("yiyan" if in_group else "dujitang")

    def _take(self, source: str) -> str:
        fetcher = fetch_yiyan if source == "yiyan" else fetch_dujitang
        retry = max(1, int(self._section().get("max_retry") or 3))
        recent = self._load_recent()
        candidate = ""
        for _ in range(retry):
            candidate = fetcher()
            if candidate and candidate not in recent:
                return candidate
        if candidate:
            return candidate  # 一直重复也不卡死，返回重复的那条
        return FALLBACK[source]

    # ------------------------------------------------------------------ 斜杠指令
    async def _serve(self, source: str, kwargs: dict[str, Any]) -> tuple[bool, str | None, int]:
        """取一句，然后交给模型说（不拦截消息，靠上下文注入）。

        注入失败就直接发原文——宁可生硬，也别让用户发了命令没反应。
        """
        stream_id = str(kwargs.get("stream_id") or "")
        text = self._take(source)
        self._save_recent(text)
        label = "毒鸡汤" if source == "dujitang" else "心灵鸡汤"
        logger.info("[dyf.jitang] 指令取到%s：%s", label, text[:40])

        note = (
            f"（系统提示：用户刚发了 /{'djt' if source == 'dujitang' else 'jt'}，取到{label}一句："
            f"「{text}」。请把它自然地讲给用户，可以加一两句你自己的话，但别改这句的原意和出处。）"
        )
        injected = False
        if stream_id:
            try:
                resp = await self.ctx.maisaka.context.append(
                    stream_id=stream_id,
                    segments=[{"type": "text", "content": note}],
                    visible_text=note,
                    source_kind="plugin:dyf_jitang",
                )
                injected = not (isinstance(resp, dict) and resp.get("success") is False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dyf.jitang] 上下文注入失败：%s", exc)

        if not injected:
            if stream_id:
                await self.ctx.send.text(f"[{label}] {text}", stream_id)
            return False, f"[{label}] {text}", 1
        return True, None, 0

    @Command(
        "jt",
        description="心灵鸡汤：取一句一言，交给模型说出来",
        pattern=r"^/jt\s*$",
        aliases=["鸡汤"],
    )
    async def cmd_jt(self, **kwargs: Any) -> tuple[bool, str | None, int]:
        return await self._serve("yiyan", kwargs)

    @Command(
        "djt",
        description="毒鸡汤：取一句毒鸡汤，交给模型说出来",
        pattern=r"^/djt\s*$",
        aliases=["毒鸡汤"],
    )
    async def cmd_djt(self, **kwargs: Any) -> tuple[bool, str | None, int]:
        return await self._serve("dujitang", kwargs)

    @Tool(
        "jitang",
        description=(
            "取一句鸡汤/毒鸡汤。群聊里默认返回一言（文气、适合群里），私聊和说说里默认返回毒鸡汤。"
            "只返回文字，不负责发送：要发群就用 cross_chat_send，要发说说就用 send_feed。"
            "用户说「来句毒鸡汤」「发句鸡汤到群里」「发条说说配句鸡汤」时调用。"
        ),
        brief_description="取一句鸡汤/一言",
        parameters=[
            ToolParameterInfo(
                name="source",
                param_type=ToolParamType.STRING,
                description="一般不要填。只有用户明确要求换来源时才填：dujitang=毒鸡汤，yiyan=一言；留空按当前聊天自动选（群=yiyan，私聊/说说=dujitang）",
                required=False,
            ),
        ],
        timeout_ms=20000,
    )
    async def tool_jitang(self, source: str = "", **kwargs: Any) -> str:
        picked = self._pick_source(source, kwargs)
        text = self._take(picked)
        self._save_recent(text)
        label = "毒鸡汤" if picked == "dujitang" else "一言"
        logger.info("[dyf.jitang] 取到%s：%s", label, text[:40])
        return f"[{label}] {text}"


def create_plugin() -> MaiBotPlugin:
    return JitangPlugin()
