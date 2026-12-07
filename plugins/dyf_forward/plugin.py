# -*- coding: utf-8 -*-
"""dyf.forward —— 监控指定人，把他说的话原样转发到通知群（纯文本）。

数据流：
  任意会话收到消息 → 判断发送者是否在 watch.users 里 → ctx.send.text 到 watch.target_group
不经过模型、不改写、不加表情、不转语音。
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

_PLUGIN_DIR = Path(__file__).resolve().parent
for _extra in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

import dyf_shared as S  # noqa: E402

LOG_PATH = Path(r"C:\Users\YOUR_NAME\Desktop\UESTC\Agent\日程\forward.log")
CONFIG_PATH = _PLUGIN_DIR / "config.toml"
VOICE_SUPPRESS_PATH = Path(r"C:\Users\YOUR_NAME\Desktop\UESTC\Agent\日程\voice_suppress.json")
PLANNER_SUPPRESS_PATH = Path(r"C:\Users\YOUR_NAME\Desktop\UESTC\Agent\日程\planner_suppress.json")


def _log(text: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except Exception:
        pass


def _stream_id_of(result: Any) -> str:
    data = result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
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


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default="1.0.0", description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class WatchRule(PluginConfigBase):
    __ui_label__ = "监控账号"

    user: str = Field(default="", description="要监控的 QQ 号（只填数字）")
    keywords: list[str] = Field(
        default_factory=list,
        description="这个账号的关键词：留空=全部转发；填了就命中任意一个才转发",
    )


class WatchSection(PluginConfigBase):
    __ui_label__ = "监控规则"

    rules: list["WatchRule"] = Field(
        default_factory=list,
        description="监控规则：每个账号一条，各自配置关键词",
    )
    target_groups: list[str] = Field(
        default_factory=list,
        description="转发目标群号（可多个）",
    )
    mute_target_seconds: int = Field(default=90, description="转发后目标群静默秒数（0=不静默）")
    prefix_nickname: bool = Field(default=True, description="转发时带上发送者昵称")
    include_source: bool = Field(default=True, description="转发时标注来源（群号或私聊）")
    ignore_users: list[str] = Field(
        default_factory=lambda: ["1000000002"],
        description="忽略的发送者（机器人自己，防止自转发循环）",
    )


class Config(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    watch: WatchSection = Field(default_factory=WatchSection)


class ForwardPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}
        self._streams: dict[str, str] = {}
        self._seen: dict[str, float] = {}
        self._cfg_mtime: float = -1.0

    async def on_load(self) -> None:
        _log("plugin loaded")
        self._load_cfg()

    async def on_unload(self) -> None:
        _log("plugin unloaded")


    def _load_cfg(self) -> dict[str, Any]:
        """直接读插件自己的 config.toml。宿主不保证调用 on_config_update，所以这里自取。"""
        try:
            mtime = CONFIG_PATH.stat().st_mtime
        except Exception:
            return self._cfg or {}
        if getattr(self, "_cfg_mtime", -1.0) == mtime and self._cfg:
            return self._cfg
        try:
            data = S.read_toml(CONFIG_PATH) or {}
        except Exception as exc:  # noqa: BLE001
            _log(f"config read failed: {exc}")
            return self._cfg or {}
        self._cfg = data
        self._cfg_mtime = mtime
        watch = data.get("watch") or {}
        _log(f"config loaded from file: rules={[(r.get('user'), r.get('keywords')) for r in (watch.get('rules') or [])]} targets={watch.get('target_groups')}")
        return self._cfg

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._cfg = config_data or {}
        self._streams = {}
        try:
            watch = self._load_cfg().get("watch") or {}
            _log(f"config updated: users={watch.get('users')} target={watch.get('target_group')} scope={scope}")
        except Exception:
            pass

    # ------------------------------------------------------------------ hooks

    @HookHandler(
        "chat.receive.after_process",
        name="forward_watched_user_after",
        description="被监控的人说话时，把文字原样转发到通知群（after_process）",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=8000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive_after(self, message: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        if await self._handle(message, "after_process"):
            _log("[after_process] aborted planner (message already forwarded)")
            return {"action": "abort", "custom_result": {"reason": "dyf.forward 已转发，跳过模型回复"}}
        return None

    @HookHandler(
        "chat.receive.before_process",
        name="forward_watched_user_before",
        description="被监控的人说话时，把文字原样转发到通知群（before_process 兜底）",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=8000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive_before(self, message: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        if await self._handle(message, "before_process"):
            _log("[before_process] aborted planner (message already forwarded)")
            return {"action": "abort", "custom_result": {"reason": "dyf.forward 已转发，跳过模型回复"}}
        return None


    @HookHandler(
        "maisaka.planner.before_request",
        name="mute_after_forward",
        description="转发后的一小段时间内，目标群不跑 planner（避免机器人对转发内容补话）",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=3000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_planner_before(self, items: Any = None, session_id: str = "", **kwargs: Any) -> dict[str, Any] | None:
        try:
            sid = str(session_id or kwargs.get("stream_id") or kwargs.get("chat_id") or "")
            if sid and self._is_planner_suppressed(sid):
                _log(f"[planner] suppressed session={sid}")
                return {"action": "abort", "custom_result": {"reason": "dyf.forward 转发后静默期内，不回复"}}
        except Exception as exc:  # noqa: BLE001
            _log(f"planner hook error: {exc}")
        return None

    async def _handle(self, message: Any, stage: str) -> bool:
        try:
            watch = self._load_cfg().get("watch") or {}
            targets: list[str] = []
            for item in [str(x).strip() for x in (watch.get("target_groups") or []) if str(x).strip()]:
                if item not in targets:
                    targets.append(item)
            ignores = watch.get("ignore_users") or []
            if not targets:
                return False

            raw = S.unpack_message(message)
            if not raw:
                _log(f"[{stage}] unpack failed: {type(message).__name__}")
                return False

            info = raw.get("message_info") or {}
            if not isinstance(info, dict):
                info = {}
            user_info = info.get("user_info") or {}
            group_info = info.get("group_info") or {}
            user_id = str(user_info.get("user_id") or "").strip()
            group_id = str(group_info.get("group_id") or "").strip()
            text = S.plain_text(raw).strip()
            segs_probe = S.segments_of(raw, "raw_message", "message", "segments")
            probe_types = [str((x or {}).get("type") or "") for x in segs_probe if isinstance(x, dict)]
            has_media = any(x in ("image", "emoji") for x in probe_types)

            rules = [r for r in (watch.get("rules") or []) if isinstance(r, dict)]
            rule = next((r for r in rules if str(r.get("user") or "").strip() == user_id), None)
            matched = rule is not None
            rule_kws = [str(k) for k in ((rule or {}).get("keywords") or []) if str(k).strip()]
            _log(f"[{stage}] seen user={user_id!r} group={group_id!r} matched={matched} kw={rule_kws} len={len(text)} media={has_media}")

            if not matched:
                return False
            if not text and not has_media:
                return False
            if ignores and user_id in [str(u) for u in ignores]:
                return False

            keywords = rule_kws
            if keywords:
                # 配了关键词就严格要求：必须有文字且命中任意一个（纯图片不转）
                if not text:
                    _log(f"[{stage}] skip: {user_id} 发了纯图片/无文字消息，关键词 {keywords} 无法命中，不转发")
                    return False
                hit = [k for k in keywords if k in text]
                if not hit:
                    _log(f"[{stage}] skip: no keyword hit for {user_id} (need one of {keywords}) text={text[:40]}")
                    return False
                _log(f"[{stage}] keyword hit for {user_id}: {hit}")

            dests = [x for x in targets if not (group_id and group_id == x)]
            if not dests:
                _log(f"[{stage}] skip: source group {group_id} is one of the targets")
                return False

            # 去重：before/after 两个 hook 可能都触发同一条消息
            msg_id = str(raw.get("message_id") or "")
            now_ts = time.time()
            self._seen = {k: v for k, v in self._seen.items() if now_ts - v < 600}
            if msg_id and msg_id in self._seen:
                return False
            if msg_id:
                self._seen[msg_id] = now_ts

            platform = str(raw.get("platform") or "qq")
            nick = str(user_info.get("user_nickname") or user_id)
            body = text
            if watch.get("prefix_nickname", True):
                body = f"【{nick}】{body}"
            if watch.get("include_source", True):
                where = f"群{group_id}" if group_id else "私聊"
                body = f"{body}\n（来自{where}）"

            delivered = False
            for target in dests:
                stream = await self._resolve_target(platform, target)
                if not stream:
                    _log(f"FAILED: cannot resolve target group {target}")
                    continue
                self._suppress_voice(stream, target, 180)
                self._suppress_planner(stream, target, int(watch.get("mute_target_seconds") or 90))
                sent = False
                if has_media:
                    segs, img_n = await self._build_segments(raw, msg_id, str(raw.get("session_id") or ""), text)
                    if segs:
                        sent = await self.ctx.send.hybrid(segs, stream)
                        if sent:
                            _log(f"FORWARDED(hybrid) from={user_id} -> {target} text={text[:40]} images={img_n} segs={[x.get('type') for x in segs]}")
                        else:
                            _log(f"send.hybrid falsy for {target}, fallback to text")
                    else:
                        _log("media detected but no image bytes obtained, fallback to text")
                if not sent and body:
                    sent = await self.ctx.send.text(body, stream)
                    if sent:
                        _log(f"FORWARDED(text) from={user_id} group={group_id or 'private'} -> {target} text={text[:60]}")
                    else:
                        _log(f"send.text falsy for target {target} (stream={stream})")
                if sent:
                    delivered = True
            return delivered
        except Exception as exc:  # noqa: BLE001
            _log(f"ERROR: {type(exc).__name__}: {exc}")
            return False

    # ------------------------------------------------------------- internals



    async def _build_segments(self, raw: dict[str, Any], msg_id: str, source_stream: str, text: str = "") -> tuple[list[dict[str, Any]], int]:
        """把原消息拼成 hybrid 段（文字+图片 base64）。返回 (segments, 图片数量)。"""
        segs = S.segments_of(raw, "raw_message", "message", "segments")
        types = [str((s or {}).get("type") or "") for s in segs if isinstance(s, dict)]
        has_media = any(x in ("image", "emoji") for x in types)
        if not has_media:
            return [], 0

        full = None
        if msg_id:
            try:
                full = await self.ctx.message.get_by_id(msg_id, stream_id=source_stream, include_binary_data=True)
            except Exception as exc:  # noqa: BLE001
                _log(f"get_by_id failed: {exc}")

        source_segs = segs
        if isinstance(full, dict):
            cand = full.get("raw_message") or full.get("message") or full.get("segments")
            if isinstance(cand, list) and cand:
                source_segs = [x for x in cand if isinstance(x, dict)]

        out: list[dict[str, Any]] = []
        images = 0
        # 文字以 hook 里的原文为准，永远放第一段（get_by_id 的段里常常没有文字）
        if text and text.strip():
            out.append({"type": "text", "content": text.strip()})
        for seg in source_segs:
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type") or "").lower()
            if stype in ("image", "emoji"):
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                b64 = str(seg.get("binary_data_base64") or data.get("binary_data_base64") or "")
                if b64:
                    out.append({"type": "image", "content": b64})
                    images += 1
        return out, images


    def _suppress_planner(self, stream_id: str, group_id: str, seconds: int) -> None:
        """转发后让目标群的 planner 静默一段时间，避免机器人对转发内容补话。"""
        if seconds <= 0:
            return
        try:
            data: dict[str, Any] = {}
            if PLANNER_SUPPRESS_PATH.exists():
                try:
                    raw = json.loads(PLANNER_SUPPRESS_PATH.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data = raw
                except Exception:
                    data = {}
            now = time.time()
            data = {k: v for k, v in data.items() if float(v) > now}
            keys = [str(stream_id)]
            if group_id:
                keys += [str(group_id), f"stream:group:{group_id}", f"qq_group_{group_id}"]
            for k in keys:
                if k:
                    data[k] = now + seconds
            PLANNER_SUPPRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
            PLANNER_SUPPRESS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            _log(f"planner suppressed keys={keys} for {seconds}s")
        except Exception as exc:  # noqa: BLE001
            _log(f"suppress planner failed: {exc}")

    def _is_planner_suppressed(self, session_id: str) -> bool:
        try:
            if not PLANNER_SUPPRESS_PATH.exists():
                return False
            data = json.loads(PLANNER_SUPPRESS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            now = time.time()
            key = str(session_id or "")
            for k, exp in data.items():
                try:
                    if not exp or float(exp) <= now:
                        continue
                except Exception:
                    continue
                if k == key or (k and k in key) or (key and key in k):
                    return True
            return False
        except Exception:
            return False

    def _suppress_voice(self, stream_id: str, group_id: str = "", seconds: int = 180) -> None:
        """转发出去的这一轮禁止 dyf_media 转语音（按多种 key 形态登记）。"""
        try:
            data: dict[str, Any] = {}
            if VOICE_SUPPRESS_PATH.exists():
                try:
                    raw = json.loads(VOICE_SUPPRESS_PATH.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data = raw
                except Exception:
                    data = {}
            now = time.time()
            data = {k: v for k, v in data.items() if float(v) > now}
            keys = [str(stream_id)]
            if group_id:
                keys += [str(group_id), f"stream:group:{group_id}", f"qq_group_{group_id}"]
            for k in keys:
                if k:
                    data[k] = now + seconds
            VOICE_SUPPRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
            VOICE_SUPPRESS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            _log(f"voice suppressed keys={keys} for {seconds}s")
        except Exception as exc:  # noqa: BLE001
            _log(f"suppress voice failed: {exc}")

    async def _resolve_target(self, platform: str, target: str) -> str:
        cached = self._streams.get(target)
        if cached:
            return cached
        try:
            found = await self.ctx.chat.get_stream_by_group_id(target, platform=platform)
            stream = _stream_id_of(found)
            if stream:
                self._streams[target] = stream
                return stream
        except Exception as exc:  # noqa: BLE001
            _log(f"get_stream_by_group_id failed: {exc}")
        try:
            opened = await self.ctx.chat.open_session(platform=platform, chat_type="group", group_id=target)
            stream = _stream_id_of(opened)
            if stream:
                self._streams[target] = stream
                return stream
        except Exception as exc:  # noqa: BLE001
            _log(f"open_session failed: {exc}")
        return ""


def create_plugin() -> MaiBotPlugin:
    return ForwardPlugin()
