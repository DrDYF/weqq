# -*- coding: utf-8 -*-
"""dyf.cross_chat —— 私聊里指派，让麦麦在指定群里开口。

用法（只在私聊生效）：
    @1105779714 大家都来打MC          立即发到 1105779714 群
    @1105779714 +30s 大家都来打MC     30 秒后发
    @1105779714 +5m  大家都来打MC     5 分钟后发
    发 1105779714 内容                同上（等价写法）

目标一律按「QQ 群号」处理（不解析成 QQ 号）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from maibot_sdk import (
    Field,
    HookHandler,
    MaiBotPlugin,
    PluginConfigBase,
    Tool,
)
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder, ToolParamType, ToolParameterInfo

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dyf_shared as S  # noqa: E402

LOG_PATH = Path(r"C:\Users\Dr_DYF\Desktop\UESTC\Agent\日程\cross_chat.log")
PENDING_PATH = Path(r"C:\Users\Dr_DYF\Desktop\UESTC\Agent\日程\cross_chat_pending.json")
VOICE_SUPPRESS_PATH = Path(r"C:\Users\Dr_DYF\Desktop\UESTC\Agent\日程\voice_suppress.json")
MEDIA_DIR = Path(r"C:\Users\Dr_DYF\Desktop\UESTC\Agent\日程\cross_chat_media")

# 去掉开头的 @机器人 / 昵称 / +1 之类；但 @数字（群号）和 @今/明/后 天 必须保留
_PREFIX_TOKEN_RE = re.compile(r"^(?:<qqbot-at-user[^>]*/>|@(?![0-9今明后大])\S+\s*|\+\d+\s*)")


def _strip_prefix(text: str, keep: frozenset[str] = frozenset()) -> str:
    """剥掉开头的 @机器人 / 昵称；但 keep 里的名字（群别名）要留着，否则 @四人帮 会被当成提到人。"""
    prev = None
    while prev != text:
        prev = text
        match = _PREFIX_TOKEN_RE.match(text)
        if not match:
            break
        token = match.group(0).strip().lstrip("@").strip()
        if token in keep:
            break
        text = text[match.end():].strip()
    return text


# 指令解析：@群号 [时间] 内容
# 目标可以是群号、群名或 [aliases] 里的别名；数字优先
_HEAD_RE = re.compile(r"^(?:@|发到|发群|发)\s*([0-9]{5,12}|[^\s@]{1,16})\s+(.*)$", re.IGNORECASE | re.DOTALL)
_TIME_WORDS = {"今", "明", "后", "大后", "今天", "明天", "后天", "大后天"}
_REL_RE = re.compile(r"^\+\s*(\d+)\s*(秒|s|分|m|时|h)?\s*(.*)$", re.IGNORECASE | re.DOTALL)
_ABS_FULL_RE = re.compile(r"^@\s*(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})\s*(.*)$", re.DOTALL)
_ABS_MD_RE = re.compile(r"^@\s*(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})\s*(.*)$", re.DOTALL)
_ABS_WORD_RE = re.compile(r"^@\s*(今|明|后|大后)天\s*(\d{1,2})[:：](\d{1,2})\s*(.*)$", re.DOTALL)
_ABS_HM_RE = re.compile(r"^@\s*(\d{1,2}):(\d{2})\s*(.*)$", re.DOTALL)


def _parse_command(text: str) -> dict[str, Any] | None:
    """解析 @群号 [相对/绝对时间] 内容。返回 group_id / delay / content / when_note。"""
    head = _HEAD_RE.match(text)
    if not head:
        return None
    group_id = head.group(1)
    if group_id in _TIME_WORDS:   # "@明天 08:30" 这种是时间，不是群
        return None
    rest = (head.group(2) or "").strip()
    now = datetime.now()

    def build(delay: int, content: str, note: str) -> dict[str, Any]:
        return {"group_id": group_id, "delay": max(0, int(delay)), "content": (content or "").strip(), "when_note": note}

    # +30s / +5m / +2h
    m = _REL_RE.match(rest)
    if m:
        num = int(m.group(1))
        unit = (m.group(2) or "s").lower()
        mult = {"s": 1, "秒": 1, "m": 60, "分": 60, "h": 3600, "时": 3600}.get(unit, 1)
        return build(num * mult, m.group(3), f"{num}{m.group(2) or '秒'}后")

    # @2026-11-16 08:30
    m = _ABS_FULL_RE.match(rest)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))
        except ValueError:
            return None
        return build((dt - now).total_seconds(), m.group(6), dt.strftime('%m-%d %H:%M'))

    # @11-16 08:30（今年；已过则明年）
    m = _ABS_MD_RE.match(rest)
    if m:
        try:
            dt = datetime(now.year, int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
        except ValueError:
            return None
        if dt < now:
            try:
                dt = dt.replace(year=now.year + 1)
            except ValueError:
                return None
        return build((dt - now).total_seconds(), m.group(5), dt.strftime('%m-%d %H:%M'))

    # @明天 08:30 / @今天 20:00
    m = _ABS_WORD_RE.match(rest)
    if m:
        days = {"今": 0, "明": 1, "后": 2, "大后": 3}[m.group(1)]
        try:
            dt = (now + timedelta(days=days)).replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
        except ValueError:
            return None
        return build((dt - now).total_seconds(), m.group(4), dt.strftime('%m-%d %H:%M'))

    # @08:30（今天；已过则明天）
    m = _ABS_HM_RE.match(rest)
    if m:
        try:
            dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        except ValueError:
            return None
        if dt <= now:
            dt = dt + timedelta(days=1)
        return build((dt - now).total_seconds(), m.group(3), dt.strftime('%m-%d %H:%M'))

    return build(0, rest, "立即")


def _log(text: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {text}\n"
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def _stream_id_of(result: Any) -> str:
    """从能力返回值里取 stream_id，兼容多种返回形态。"""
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


def _ok(result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("success") is False:
            return False
        return True
    return True



def _extract_images(raw: dict[str, Any], limit: int = 3) -> list[str]:
    """从入站消息里取出图片 base64（最多 limit 张）。"""
    try:
        segs = S.segments_of(raw) or []
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        if str(seg.get("type") or "") not in ("image", "picture"):
            continue
        b64 = str(seg.get("binary_data_base64") or "").strip()
        if not b64:
            data = seg.get("data")
            if isinstance(data, dict):
                b64 = str(data.get("base64") or data.get("binary_data_base64") or "").strip()
        if b64:
            out.append(b64)
        if len(out) >= limit:
            break
    return out


def _save_images(images: list[str], item_id: str) -> list[str]:
    """把图片落盘，返回文件路径列表（延时任务用，避免 base64 塞进 pending json）。"""
    if not images:
        return []
    root = MEDIA_DIR / str(item_id).replace(":", "_")
    root.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    for i, b64 in enumerate(images):
        try:
            data = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            continue
        f = root / f"{i}.png"
        f.write_bytes(data)
        paths.append(str(f))
    return paths


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default="1.0.0", description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class AllowSection(PluginConfigBase):
    __ui_label__ = "权限"

    allow_users: list[str] = Field(
        default_factory=lambda: ["qq:3428853925", "qq:3D59BA729912382B5B357C64459135FA"],
        description="允许使用的人（平台:用户ID），留空数组表示所有人",
    )


class AliasSection(PluginConfigBase):
    __ui_label__ = "群别名"

    names: list[str] = Field(
        default_factory=list,
        description="群别名，形如 四人帮=1105779714；之后发 @四人帮 内容 即可",
    )


class BehaviorSection(PluginConfigBase):
    __ui_label__ = "行为"

    ack: bool = Field(default=True, description="成功后在私聊回一条确认")
    max_delay_seconds: int = Field(default=2592000, description="最大延时秒数（默认 30 天）")
    persist_pending: bool = Field(default=True, description="延时任务写入磁盘，重启后自动恢复")


class Config(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    allow: AllowSection = Field(default_factory=AllowSection)
    aliases: AliasSection = Field(default_factory=AliasSection)
    behavior: BehaviorSection = Field(default_factory=BehaviorSection)


class CrossChatPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    async def on_load(self) -> None:
        _log("plugin loaded")
        await self._restore_pending()

    async def on_unload(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        _log("plugin unloaded")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._cfg = config_data or {}

    # ------------------------------------------------------------------ hook

    @HookHandler(
        "chat.receive.after_process",
        name="cross_chat_dispatch",
        description="私聊里收到「@群号 内容」时代发到目标群，并中止本轮正常回复",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=20000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive(self, message: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        try:
            raw = S.unpack_message(message)
            if not raw:
                return None

            info = raw.get("message_info") or {}
            if not isinstance(info, dict):
                info = {}
            group_info = info.get("group_info") or {}
            if group_info:
                return None  # 只在私聊生效

            user_info = info.get("user_info") or {}
            user_id = str(user_info.get("user_id") or "")
            if not user_id:
                return None

            platform = str(raw.get("platform") or "qq")
            source_stream = str(raw.get("session_id") or "")
            if not source_stream:
                return None

            text = S.plain_text(raw).strip()
            if not text:
                return None
            text = _strip_prefix(text, frozenset(self._alias_map().keys()))

            parsed = _parse_command(text)
            if not parsed:
                return None

            allow = (self._cfg.get("allow") or {}).get("allow_users")
            if isinstance(allow, list) and allow:
                if not S.is_allowed(platform, user_id, allow):
                    return None

            group_id, target_err = await self._resolve_target(platform, parsed["group_id"])
            if target_err:
                await self._ack(source_stream, target_err)
                return {"action": "abort", "custom_result": {"reason": "dyf.cross_chat 目标无法解析"}}
            content = parsed["content"]
            images = _extract_images(raw)
            delay = parsed["delay"]
            when_note = parsed["when_note"]
            if not content and not images:
                return None

            limit = int((self._cfg.get("behavior") or {}).get("max_delay_seconds") or 2592000)
            if delay > limit:
                await self._ack(source_stream, f"时间太远（上限 {int(limit/3600)} 小时），请缩短一些")
                return {"action": "abort", "custom_result": {"reason": "延时超限"}}

            if delay <= 0:
                ok, detail = await self._deliver(platform, group_id, content, source_stream, images)
                if (self._cfg.get("behavior") or {}).get("ack", True):
                    await self._ack(source_stream, detail if ok else f"发送失败：{detail}")
                return {"action": "abort", "custom_result": {"reason": "dyf.cross_chat 已代发"}}

            # 延时发送：写入磁盘队列，重启后自动恢复
            due = time.time() + delay
            item_id = f"{group_id}:{int(due)}"
            merged = False
            existing = self._pending_find(item_id)
            if existing:
                # 同群同一秒 -> 合并内容（换行拼接），取消旧任务后用合并内容重排
                old_content = str(existing.get("content") or "")
                content = (old_content + "\n" + content) if old_content else content
                due = float(existing.get("due") or due)
                merged = True
                old_task = self._tasks.pop(item_id, None)
                if old_task is not None:
                    old_task.cancel()
                _log(f"MERGED same-time task group={group_id} id={item_id} -> 内容合并为 {content[:80]}")
            image_paths = _save_images(images, item_id)
            if (self._cfg.get("behavior") or {}).get("persist_pending", True):
                self._pending_upsert({
                    "id": item_id,
                    "platform": platform,
                    "group_id": group_id,
                    "content": content,
                    "source_stream": source_stream,
                    "due": due,
                    "images": image_paths,
                })
            remain = max(0, int(due - time.time()))
            self._spawn_delayed(platform, group_id, content, source_stream, remain, item_id, image_paths)
            if (self._cfg.get("behavior") or {}).get("ack", True):
                if merged:
                    await self._ack(source_stream, f"同一时刻已有任务，已合并为一条（{when_note} 在群 {group_id}）：{content}")
                else:
                    await self._ack(source_stream, f"好，{when_note}（约 {int(delay)} 秒后）在群 {group_id} 发：{content}")
            _log(f"SCHEDULED group={group_id} delay={delay}s by {platform}:{user_id} id={item_id} merged={merged}")
            return {"action": "abort", "custom_result": {"reason": "dyf.cross_chat 已排程"}}
        except Exception as exc:  # noqa: BLE001
            _log(f"ERROR hook: {type(exc).__name__}: {exc}")
            return None

    # ------------------------------------------------------------- internals

    async def _ack(self, stream_id: str, text: str) -> None:
        try:
            await self.ctx.send.text(text, stream_id)
        except Exception as exc:  # noqa: BLE001
            _log(f"ack failed: {exc}")

    def _spawn_delayed(self, platform: str, group_id: str, content: str, source: str, delay: int, item_id: str, images: list[str] | None = None) -> None:
        task = asyncio.create_task(
            self._delayed(platform, group_id, content, source, delay, item_id, images),
            name=f"cross_chat_{item_id}",
        )
        self._tasks[item_id] = task
        task.add_done_callback(lambda _t, k=item_id: self._tasks.pop(k, None))

    async def _delayed(self, platform: str, group_id: str, content: str, source: str, delay: float, item_id: str = "", images: list[str] | None = None) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            _log(f"CANCELLED group={group_id} item={item_id}")
            return
        ok, detail = await self._deliver(platform, group_id, content, source, images)
        if item_id:
            self._pending_remove(item_id)
        if (self._cfg.get("behavior") or {}).get("ack", True):
            await self._ack(source, detail if ok else f"延时发送失败：{detail}")

    # ---- 延时队列持久化（关机/重启不丢） ----

    def _pending_load(self) -> list[dict[str, Any]]:
        try:
            if not PENDING_PATH.exists():
                return []
            data = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except Exception as exc:  # noqa: BLE001
            _log(f"pending load failed: {exc}")
            return []

    def _pending_save(self, items: list[dict[str, Any]]) -> None:
        try:
            PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
            PENDING_PATH.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            _log(f"pending save failed: {exc}")

    def _pending_find(self, item_id: str) -> dict[str, Any] | None:
        for x in self._pending_load():
            if str(x.get("id")) == str(item_id):
                return x
        return None

    def _pending_upsert(self, item: dict[str, Any]) -> None:
        items = [x for x in self._pending_load() if x.get("id") != item.get("id")]
        items.append(item)
        self._pending_save(items)

    def _pending_remove(self, item_id: str) -> None:
        items = [x for x in self._pending_load() if x.get("id") != item_id]
        self._pending_save(items)

    async def _restore_pending(self) -> None:
        items = self._pending_load()
        if not items:
            return
        keep: list[dict[str, Any]] = []
        now = time.time()
        for item in items:
            try:
                due = float(item.get("due") or 0)
                platform = str(item.get("platform") or "qq")
                group_id = str(item.get("group_id") or "")
                content = str(item.get("content") or "")
                source = str(item.get("source_stream") or "")
                item_id = str(item.get("id") or "")
                if not group_id or (not content and not item.get("images")):
                    continue
                if due <= now:
                    # 已经过期（关机期间到点）：立刻补发
                    _log(f"RESTORE overdue -> 立即补发 group={group_id} content={content[:40]}")
                    self._spawn_delayed(platform, group_id, content, source, 0, item_id, [str(x) for x in (item.get("images") or [])])
                else:
                    wait = min(due - now, 86400.0)
                    _log(f"RESTORE group={group_id} 还有 {int(due - now)} 秒")
                    self._spawn_delayed(platform, group_id, content, source, wait, item_id, [str(x) for x in (item.get("images") or [])])
                keep.append(item)
            except Exception as exc:  # noqa: BLE001
                _log(f"restore item failed: {exc}")
        _log(f"restored {len(keep)} pending task(s)")

    # ---- 让 dyf_media 对代发消息强制纯文字 ----

    def _suppress_voice(self, stream_id: str, group_id: str = "", seconds: int = 300) -> None:
        """把该群的所有可能 session 形态都登记进去，避免 key 对不上。"""
        try:
            path = VOICE_SUPPRESS_PATH
            data: dict[str, Any] = {}
            if path.exists():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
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
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            _log(f"voice suppressed keys={keys} for {seconds}s")
        except Exception as exc:  # noqa: BLE001
            _log(f"suppress voice failed: {exc}")

    async def _resolve_stream(self, platform: str, group_id: str) -> str:
        """先找已有群流，找不到再打开/创建。"""
        try:
            found = await self.ctx.chat.get_stream_by_group_id(group_id, platform=platform)
            stream_id = _stream_id_of(found)
            if stream_id:
                return stream_id
        except Exception as exc:  # noqa: BLE001
            _log(f"get_stream_by_group_id failed: {exc}")

        try:
            opened = await self.ctx.chat.open_session(platform=platform, chat_type="group", group_id=group_id)
            return _stream_id_of(opened)
        except Exception as exc:  # noqa: BLE001
            _log(f"open_session failed: {exc}")
            return ""

    # ------------------------------------------------------------------ 目标解析
    def _alias_map(self) -> dict[str, str]:
        """config 里 [aliases].names = ["四人帮=1105779714", ...]"""
        rows = (self._cfg.get("aliases") or {}).get("names") or []
        mapping: dict[str, str] = {}
        for item in rows:
            text = str(item or "").strip()
            if not text or "=" not in text:
                continue
            name, gid = text.split("=", 1)
            name, gid = name.strip(), gid.strip()
            if name and gid.isdigit():
                mapping[name] = gid
        return mapping

    async def _resolve_target(self, platform: str, token: str) -> tuple[str, str]:
        """把 @后面那串 变成真群号：数字直接用，别名查配置，其余按群名匹配。"""
        token = str(token or "").strip()
        if token.isdigit() and 5 <= len(token) <= 12:
            return token, ""

        aliases = self._alias_map()
        if token in aliases:
            return aliases[token], ""

        try:
            result = await self.ctx.call_capability("chat.get_group_streams", platform=platform)
        except Exception as exc:  # noqa: BLE001
            return "", f"查群列表失败：{exc}"
        streams = (result or {}).get("streams") or []

        def norm(value: Any) -> str:
            return str(value or "").strip().lower()

        exact = [s for s in streams if norm(s.get("group_name")) == norm(token)]
        partial = [s for s in streams if norm(token) and norm(token) in norm(s.get("group_name"))]
        picked = exact or partial
        if len(picked) == 1:
            gid = str(picked[0].get("group_id") or "").strip()
            if gid:
                return gid, ""
        if not picked:
            known = "、".join(
                f"{s.get('group_name')}({s.get('group_id')})" for s in streams[:8] if s.get("group_name")
            ) or "（还没见过任何群）"
            return "", f"没找到群「{token}」。已知群：{known}"
        names = "、".join(f"{s.get('group_name')}({s.get('group_id')})" for s in picked[:5])
        return "", f"「{token}」匹配到多个群，写全名或在 [aliases] 里加别名：{names}"

    async def _deliver(self, platform: str, group_id: str, content: str, source: str, images: list[str] | None = None) -> tuple[bool, str]:
        stream_id = await self._resolve_stream(platform, group_id)
        if not stream_id:
            _log(f"DELIVER FAILED group={group_id} reason=no stream")
            return False, f"找不到群 {group_id} 的聊天流"

        self._suppress_voice(stream_id, group_id)

        # 首选：插件直接把原文发到目标群（不经过模型 → 100% 原文、纯文字、不转语音）
        try:
            # 一条消息发出去：文字 + 图片合成同一条（send.hybrid）
            segs: list[dict[str, Any]] = []
            if content:
                # 模型有时写 @123456，有时直接写 CQ 码 [CQ:at,qq=123456]，
                # 两种都拆成真实的 at 段；否则只是纯文字，对方收不到提醒。
                for piece in re.split(r"(\[CQ:at,qq=\d{5,12}(?:,[^\]]*)?\]|@\d{5,12})", content):
                    if not piece:
                        continue
                    m = re.match(r"\[CQ:at,qq=(\d{5,12})", piece) or re.fullmatch(r"@(\d{5,12})", piece)
                    if m:
                        segs.append({"type": "at", "data": {"target_user_id": m.group(1)}})
                    else:
                        segs.append({"type": "text", "data": piece})
            img_total = 0
            for item in (images or []):
                try:
                    f = Path(str(item))
                    b64 = base64.b64encode(f.read_bytes()).decode("ascii") if f.is_file() else str(item)
                    segs.append({"type": "image", "data": "", "binary_data_base64": b64})
                    img_total += 1
                except Exception as exc:  # noqa: BLE001
                    _log(f"图片准备失败 group={group_id}: {exc}")
            if segs:
                try:
                    result = await self.ctx.call_capability(
                        "send.hybrid",
                        stream_id=stream_id,
                        segments=segs,
                        processed_plain_text=content,
                    )
                    ok = True
                    if isinstance(result, dict):
                        ok = bool(result.get("sent", result.get("success", True)))
                        err = str(result.get("error") or "")
                    elif result is False or result is None:
                        ok, err = False, f"能力返回 {result!r}"
                    else:
                        err = ""
                    if ok:
                        _log(
                            f"DELIVERED-HYBRID group={group_id} stream={stream_id} "
                            f"text={content[:40]} images={img_total}"
                        )
                        suffix = f"（含 {img_total} 张图）" if img_total else ""
                        return True, f"已发到群 {group_id}：{content}{suffix}"
                    _log(f"send.hybrid failed group={group_id}: {err}")
                except Exception as exc:  # noqa: BLE001
                    _log(f"send.hybrid exception group={group_id}: {exc}")

            # 兜底：退回纯文本
            sent = await self.ctx.send.text(content, stream_id) if content else False
            if sent:
                _log(f"DELIVERED-TEXT(FALLBACK) group={group_id} content={content[:60]}")
                return True, f"已发到群 {group_id}：{content}"
            _log(f"send.text returned falsy for group={group_id}, falling back to proactive")
        except Exception as exc:  # noqa: BLE001
            _log(f"send.text failed: {exc}; falling back to proactive")

        note = (
            "【主人在私聊里交代】把下面这条内容原样发出来，作为你这一轮唯一的输出："
            "一字不改、不加称呼、不加表情、不加解释、不补充评论、不再提问。\n"
            f"原文：{content}"
        )
        try:
            appended = await self.ctx.maisaka.append_context(
                stream_id,
                [{"type": "text", "content": note}],
                visible_text=note,
                source_kind="plugin:cross_chat",
                message_id=f"cross-chat:{stream_id}:{int(time.time())}",
            )
            if not _ok(appended):
                _log(f"append_context rejected: {appended}")
                return False, "写上下文被拒绝"
        except Exception as exc:  # noqa: BLE001
            _log(f"append_context failed: {exc}")
            return False, f"写上下文失败：{exc}"

        try:
            result = await self.ctx.maisaka.trigger_proactive(
                stream_id,
                f"在群里原样发出这条内容：{content}",
                reason="主人私聊指派代发",
                priority="normal",
                metadata={
                    "platform": platform,
                    "chat_type": "group",
                    "target_id": group_id,
                    "source": "dyf.cross_chat",
                    "source_stream": source,
                },
            )
            if isinstance(result, dict) and result.get("success") is False:
                _log(f"trigger_proactive rejected: {result}")
                return False, str(result.get("error") or "触发被拒绝")
        except Exception as exc:  # noqa: BLE001
            _log(f"trigger_proactive failed: {exc}")
            return False, f"触发失败：{exc}"

        _log(f"DELIVERED group={group_id} stream={stream_id} content={content[:60]}")
        return True, f"已让麦麦在群 {group_id} 说话：{content}"


    @Tool(
        "cross_chat_send",
        description=(
            "往指定的 QQ 群替主人发一条消息，可选延时。用于「去 XX 群说句话」「一分钟后在群 1105779714 发吃饭」这类请求。"
            "group_id 只填群号数字；delay_seconds 填 0 表示马上发，填秒数表示延时发。"
        ),
        brief_description="往指定群代发消息",
        parameters=[
            ToolParameterInfo(name="group_id", param_type=ToolParamType.STRING, description="目标群号，只填数字，例如 1105779714"),
            ToolParameterInfo(name="content", param_type=ToolParamType.STRING, description="要发送的文字内容"),
            ToolParameterInfo(name="delay_seconds", param_type=ToolParamType.INTEGER, description="延时秒数，0 = 立即发送"),
        ],
        timeout_ms=120000,
    )
    async def tool_cross_chat_send(self, group_id: str = "", content: str = "", delay_seconds: int = 0, **kwargs: Any) -> str:
        gid = re.sub(r"\D", "", str(group_id or ""))
        text = str(content or "").strip()
        if not gid:
            return "群号没给，或者不是纯数字。"
        if not text:
            return "内容不能为空。"

        platform = str(kwargs.get("platform") or "qq").strip() or "qq"
        user_id = str(kwargs.get("user_id") or "").strip()
        allow = (self._cfg.get("allow") or {}).get("allow_users")
        if isinstance(allow, list) and allow and user_id and not S.is_allowed(platform, user_id, allow):
            return f"{platform}:{user_id} 不在白名单里，不能代发。"

        source = str(kwargs.get("stream_id") or kwargs.get("chat_id") or kwargs.get("session_id") or "")
        delay = max(0, int(delay_seconds or 0))
        if delay <= 0:
            ok, detail = await self._deliver(platform, gid, text, source)
            _log(f"TOOL send group={gid} ok={ok} content={text[:60]}")
            return detail if ok else f"发送失败：{detail}"

        limit = int((self._cfg.get("behavior") or {}).get("max_delay_seconds") or 2592000)
        if delay > limit:
            return f"时间太远（上限 {int(limit / 3600)} 小时），请缩短一些。"
        due = time.time() + delay
        item_id = f"{gid}:{int(due)}"
        if (self._cfg.get("behavior") or {}).get("persist_pending", True):
            self._pending_upsert({
                "id": item_id,
                "platform": platform,
                "group_id": gid,
                "content": text,
                "source_stream": source,
                "due": due,
                "images": [],
            })
        self._spawn_delayed(platform, gid, text, source, delay, item_id, [])
        _log(f"TOOL scheduled group={gid} delay={delay}s content={text[:60]}")
        return f"已排程：约 {delay} 秒后在群 {gid} 发「{text}」。到点我会直接发出去。"


def create_plugin() -> MaiBotPlugin:
    return CrossChatPlugin()
