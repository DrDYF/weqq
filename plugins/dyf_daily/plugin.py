# -*- coding: utf-8 -*-
"""dyf.daily —— 每天固定时间往指定群/私聊发一条内容。

为什么是插件而不是计划任务：
- 发消息必须走 MaiBot 的会话流，脱离宿主的脚本发不出去；
- 插件内 asyncio 循环比 Windows 计划任务稳，重启后不会留下孤儿进程；
- 状态写在 daily_state.json 里，记录"今天发过没有"，重启不会重复发。

内容默认取每日一言（https://v2.xxapi.cn/api/dujitang），取不到用内置兜底句子。
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from maibot_sdk import Field, MaiBotPlugin, PluginConfigBase

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0.0"

QUOTE_API = "https://v2.xxapi.cn/api/dujitang"

DEFAULT_STATE_FILE = r"C:/Users/Dr_DYF/Desktop/UESTC/Agent/日程/daily_state.json"
DEFAULT_LOG_FILE = r"C:/Users/Dr_DYF/Desktop/UESTC/Agent/日程/daily.log"

FALLBACK_QUOTES = [
    "今天也是可以把事情一件件做完的一天。",
    "慢一点没关系，方向对就行。",
    "先把最小的一步迈出去，剩下的路会自己出现。",
    "别跟昨天比，跟昨天的借口比。",
    "你现在做的事，三个月后会感谢自己。",
    "状态不好的时候，先睡一觉再说。",
    "不会的事，做三遍就会了。",
    "焦虑的本质是想得太多做得太少。",
    "把难的事拆成小段，就没有那么难了。",
    "今天不求满分，只求完成。",
]


def _log_to(path: str, text: str) -> None:
    """插件独立日志：MaiBot 日志有 0 字节轮转怪癖，关键结果另外记一份。"""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with target.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {text}\n")
    except Exception:  # noqa: BLE001
        pass


def _stream_id_of(result: Any) -> str:
    """从能力返回值里取 stream_id，兼容多种返回形态。"""
    data = result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:  # noqa: BLE001
            return ""
    if not isinstance(data, dict):
        return ""
    for key in ("stream_id", "session_id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    inner = data.get("stream")
    if isinstance(inner, dict):
        return _stream_id_of(inner)
    return ""


def fetch_quote() -> str:
    """取一条每日一言；网络不通就返回空串，由调用方用兜底句子。"""
    try:
        request = urllib.request.Request(QUOTE_API, headers={"User-Agent": "Mozilla/5.0"})
        # 直连：本机可能挂着代理，API 不需要走代理
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        text = str(payload.get("data") or "").strip()
        return text
    except Exception as exc:  # noqa: BLE001
        logger.warning("[dyf.daily] 取每日一言失败：%s", exc)
        return ""


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default="1.0.0", description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class JobSection(PluginConfigBase):
    enabled: bool = Field(default=True, description="是否启用")
    time: str = Field(default="08:00", description="本地时间 HH:MM")
    targets: list[str] = Field(default_factory=list, description="group:群号 / private:QQ号")
    mode: str = Field(default="quote", description="quote=每日一言，text=固定文本")
    text: str = Field(default="", description="mode=text 时发送的文本")
    prefix: str = Field(default="", description="正文前缀")
    suffix: str = Field(default="", description="正文后缀")


class BehaviorSection(PluginConfigBase):
    tick_seconds: int = Field(default=30, description="轮询间隔秒数")
    state_file: str = Field(default="", description="记录今天发过没有")
    log_file: str = Field(default="", description="独立日志路径")


class Config(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    job: JobSection = Field(default_factory=JobSection)
    behavior: BehaviorSection = Field(default_factory=BehaviorSection)


class DailyPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}
        self._task: asyncio.Task[Any] | None = None

    # ---------------------------------------------------------------- 生命周期
    async def on_load(self) -> None:
        _log_to(self._log_file(), f"plugin loaded v{PLUGIN_VERSION}")
        self._ensure_loop()

    async def on_unload(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        _log_to(self._log_file(), "plugin unloaded")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._cfg = config_data or {}
        self._ensure_loop()

    # ------------------------------------------------------------------- 配置
    def _raw_cfg(self) -> dict[str, Any]:
        """配置来源：热更新推的 dict，或宿主注入的原始配置。on_load 时 self._cfg 还是空的。"""
        if self._cfg:
            return self._cfg
        try:
            data = self.get_plugin_config_data()
        except Exception:  # noqa: BLE001
            return {}
        if isinstance(data, dict) and data:
            self._cfg = data
            return data
        return {}

    def _job(self) -> dict[str, Any]:
        return dict(self._raw_cfg().get("job") or {})

    def _behavior(self) -> dict[str, Any]:
        return dict(self._raw_cfg().get("behavior") or {})

    def _state_file(self) -> str:
        # on_load 时配置可能还没下发，必须留默认值，否则日志/状态写不出去
        return str(self._behavior().get("state_file") or DEFAULT_STATE_FILE)

    def _log_file(self) -> str:
        return str(self._behavior().get("log_file") or DEFAULT_LOG_FILE)

    # ------------------------------------------------------------------- 状态
    def _load_state(self) -> dict[str, Any]:
        path = self._state_file()
        if not path:
            return {}
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        path = self._state_file()
        if not path:
            return
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dyf.daily] 写状态失败：%s", exc)

    # ------------------------------------------------------------------- 发送
    async def _resolve_stream(self, target: str) -> str:
        kind, _, ident = target.partition(":")
        kind = (kind or "group").strip().lower()
        ident = ident.strip()
        if not ident:
            return ""
        try:
            if kind == "group":
                found = await self.ctx.chat.get_stream_by_group_id(ident, platform="qq")
                stream_id = _stream_id_of(found)
                if stream_id:
                    return stream_id
                opened = await self.ctx.chat.open_session(platform="qq", chat_type="group", group_id=ident)
            else:
                opened = await self.ctx.chat.open_session(platform="qq", chat_type="private", user_id=ident)
            return _stream_id_of(opened)
        except Exception as exc:  # noqa: BLE001
            _log_to(self._log_file(), f"resolve_stream failed target={target}: {exc}")
            return ""

    async def _send_text(self, target: str, text: str) -> bool:
        stream_id = await self._resolve_stream(target)
        if not stream_id:
            _log_to(self._log_file(), f"FAILED target={target} reason=no stream")
            return False
        try:
            result = await self.ctx.call_capability(
                "send.hybrid",
                stream_id=stream_id,
                segments=[{"type": "text", "data": text}],
                processed_plain_text=text,
            )
            ok = True
            if isinstance(result, dict):
                ok = bool(result.get("sent", result.get("success", True)))
            elif result is False:
                ok = False
            _log_to(self._log_file(), f"sent target={target} stream={stream_id} ok={ok} text={text[:60]}")
            return ok
        except Exception as exc:  # noqa: BLE001
            _log_to(self._log_file(), f"FAILED target={target} error={exc}")
            return False

    # ------------------------------------------------------------------- 循环
    def _ensure_loop(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="dyf_daily_loop")

    async def _loop(self) -> None:
        _log_to(self._log_file(), f"loop started cfg_keys={list(self._cfg.keys())}")
        while True:
            try:
                interval = int(self._behavior().get("tick_seconds") or 30)
                await asyncio.sleep(max(10, interval))
                _log_to(self._log_file(), f"tick now={datetime.now():%H:%M:%S} want={self._job().get('time')} job={bool(self._job())}")
                await self._tick()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                _log_to(self._log_file(), f"loop error: {exc}")
                await asyncio.sleep(30)

    async def _tick(self) -> None:
        job = self._job()
        if not job.get("enabled", True):
            return
        want = str(job.get("time") or "08:00").strip()
        now = datetime.now()
        if now.strftime("%H:%M") != want:
            return
        today = now.strftime("%Y-%m-%d")
        state = self._load_state()
        if state.get("last_date") == today:
            return

        mode = str(job.get("mode") or "quote").strip().lower()
        if mode == "text":
            body = str(job.get("text") or "").strip()
        else:
            body = await asyncio.to_thread(fetch_quote)
            if not body:
                body = FALLBACK_QUOTES[now.toordinal() % len(FALLBACK_QUOTES)]
                _log_to(self._log_file(), "api 取词失败，用兜底句子")
        if not body:
            _log_to(self._log_file(), "内容为空，跳过")
            return

        text = f"{job.get('prefix') or ''}{body}{job.get('suffix') or ''}"
        targets = [str(t) for t in (job.get("targets") or []) if str(t).strip()]
        if not targets:
            _log_to(self._log_file(), "没配 targets，跳过")
            return

        results = [await self._send_text(target, text) for target in targets]
        if any(results):
            state["last_date"] = today
            state["last_text"] = text
            self._save_state(state)


def create_plugin() -> MaiBotPlugin:
    return DailyPlugin()
