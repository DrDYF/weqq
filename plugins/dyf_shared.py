# -*- coding: utf-8 -*-
"""dyf 系列插件的公共能力（放在 plugins 根目录，插件用 sys.path 引入）。

包含：配置热加载、产物目录与保留策略、上传发送、准入判定、时间预算、日志脱敏。
之所以单独抽出来：这些逻辑原先在 5 个插件里各写一遍且口径不一致（参考 gemini_drawer
guards.py 的教训：同一个开关写过 6 遍，最后都不一致）。
"""

from __future__ import annotations

import base64
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger("dyf_shared")

_BAD_NAME = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|ghp_[A-Za-z0-9]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})")


# ------------------------------------------------------------------ 基础工具


def to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y"}
    return default


def to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def to_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def safe_name(text: str, fallback: str = "未命名", limit: int = 40) -> str:
    cleaned = _BAD_NAME.sub("", (text or "").strip()).strip(" .")
    return (cleaned or fallback)[:limit]


def redact(text: str) -> str:
    """日志脱敏：key / token 打码后再进日志。"""
    return _SECRET.sub(lambda m: m.group(1)[:6] + "***", text or "")


def clean_text(text: str, limit: int = 6000) -> str:
    text = re.sub(r"\n{4,}", "\n\n\n", (text or "").strip())
    if len(text) > limit:
        return text[:limit] + f"\n…（原文共 {len(text)} 字，已截断）"
    return text


def read_toml(path: Path) -> dict[str, Any]:
    import tomllib

    with path.open("rb") as handle:
        return tomllib.load(handle)


# ------------------------------------------------------------------ 配置热加载


@dataclass
class ConfigFile:
    """按 mtime 热加载的 TOML 配置。"""

    path: Path
    _mtime: float = -1.0
    _data: dict[str, Any] = field(default_factory=dict)

    def get(self, force: bool = False) -> dict[str, Any]:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return self._data
        if not force and mtime == self._mtime:
            return self._data
        try:
            self._data = read_toml(self.path)
            self._mtime = mtime
        except Exception as exc:  # noqa: BLE001
            logger.error("读取配置失败 %s：%s", self.path, exc)
        return self._data


# ------------------------------------------------------------------ 时间预算


@dataclass
class TimeBudget:
    """整体时间预算：每个阶段开始前查剩余，避免"宿主已超时、插件还在发结果"。"""

    total_seconds: float
    host_margin: float = 20.0
    _start: float = field(default_factory=time.monotonic)

    @property
    def remaining(self) -> float:
        return self.total_seconds - self.host_margin - (time.monotonic() - self._start)

    def can_start(self, need_seconds: float) -> bool:
        return self.remaining >= need_seconds

    def stage_timeout(self, want: float) -> float:
        return max(5.0, min(want, self.remaining))

    @property
    def expired(self) -> bool:
        return self.remaining <= 5.0


# ------------------------------------------------------------------ 准入


@dataclass
class AccessDecision:
    """准入结果。message 为 None 表示静默拒绝（不打扰群里其他人）。"""

    allowed: bool
    reason: str = ""
    message: str | None = None


def owner_key(platform: str, user_id: str) -> str:
    """归一化归属：平台只取第一段（qq_group -> qq），主体是 QQ 号。"""
    plat = (platform or "qq").split(":")[0].split("_")[0].strip() or "qq"
    return f"{plat}:{(user_id or '').strip()}"


def is_allowed(platform: str, user_id: str, allow_users: Iterable[str]) -> bool:
    """白名单只比对 QQ 号，忽略平台前缀差异（群里/私聊都能过）。"""
    allow = {str(x).strip() for x in allow_users if str(x).strip()}
    if not allow:
        return True
    uid = (user_id or "").strip()
    if not uid:
        return False
    for entry in allow:
        if entry.split(":")[-1].strip() == uid:
            return True
    return False


def evaluate_access(
    *,
    platform: str,
    user_id: str,
    group_id: str,
    allow_users: Iterable[str],
    allow_in_group: bool,
    enabled: bool = True,
    allow_groups: Iterable[str] | None = None,
) -> AccessDecision:
    if not enabled:
        return AccessDecision(False, "功能已关闭")
    if group_id:
        if not allow_in_group:
            return AccessDecision(False, "群聊不允许调用", None)
        # 群里按"群白名单"判断：group_id 传进来时不一定带发送者 user_id
        groups = [str(g).strip() for g in (allow_groups or []) if str(g).strip()]
        if groups and any(g.split(":")[-1] == str(group_id) for g in groups):
            return AccessDecision(True)
        if is_allowed(platform, user_id, allow_users):
            return AccessDecision(True)
        if groups:
            return AccessDecision(False, f"群 {group_id} 不在允许列表", None)
        return AccessDecision(False, "群聊不允许调用", None)
    if is_allowed(platform, user_id, allow_users):
        return AccessDecision(True)
    return AccessDecision(False, f"{owner_key(platform, user_id)} 不在白名单", None)


# ------------------------------------------------------------------ 产物与保留


def artifacts_dir(root: str | Path, category: str, topic: str) -> Path:
    """<root>/<category>/<YYYYMMDD-主题>/"""
    folder = Path(root) / category / f"{datetime.now().strftime('%Y%m%d')}-{safe_name(topic)}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _tree_stats(path: Path) -> tuple[int, int]:
    files = 0
    size = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                files += 1
                size += item.stat().st_size
        except OSError:
            continue
    return files, size


def prune(
    root: Path,
    *,
    max_age_days: float,
    max_files: int = 0,
    max_bytes: int = 0,
    dry_run: bool = False,
) -> dict[str, int]:
    """清理 root 下过旧/超量的内容，只碰 root 自己的子项。

    安全约束（照 maimai retention.py 的做法）：删除前必须确认目标绝对路径在 root 内，
    且不是 root 本身、不是符号链接，避免 Windows 递归删除误伤。
    """
    root = Path(root).resolve()
    result = {"removed": 0, "freed_bytes": 0}
    if not root.is_dir():
        return result
    now = time.time()
    cutoff = now - max_age_days * 86400

    def owned(path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return resolved != root and root in resolved.parents and not path.is_symlink()

    entries = sorted(root.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0)
    for entry in entries:
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if max_age_days > 0 and mtime < cutoff and owned(entry):
            files, size = _tree_stats(entry) if entry.is_dir() else (1, entry.stat().st_size)
            if not dry_run:
                import shutil

                shutil.rmtree(entry, ignore_errors=True) if entry.is_dir() else entry.unlink(missing_ok=True)
            result["removed"] += 1
            result["freed_bytes"] += size
            logger.info("清理过期产物：%s（%d 个文件，%.1f MB）", entry.name, files, size / 1048576)

    # 数量/容量上限：从最旧的开始继续删
    if max_files > 0 or max_bytes > 0:
        files = sorted(
            (p for p in root.rglob("*") if p.is_file()), key=lambda p: p.stat().st_mtime if p.exists() else 0
        )
        total = sum(p.stat().st_size for p in files if p.exists())
        count = len(files)
        for path in files:
            if (max_files <= 0 or count <= max_files) and (max_bytes <= 0 or total <= max_bytes):
                break
            if not owned(path):
                continue
            try:
                size = path.stat().st_size
                if not dry_run:
                    path.unlink(missing_ok=True)
                count -= 1
                total -= size
                result["removed"] += 1
                result["freed_bytes"] += size
            except OSError:
                continue
    return result


# ------------------------------------------------------------------ 发送


async def resolve_stream_id(
    ctx: Any, *, stream_id: str = "", user_id: str = "", group_id: str = "", platform: str = "qq"
) -> str:
    """拿到会话的 stream_id：优先用传入值，否则按群号/用户号反查。"""
    if stream_id:
        return str(stream_id)
    try:
        if group_id:
            res = await ctx.chat.get_stream_by_group_id(str(group_id))
        elif user_id:
            res = await ctx.chat.get_stream_by_user_id(str(user_id), platform=platform or "qq")
        else:
            return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("反查 stream_id 失败（user=%s group=%s）：%s", user_id, group_id, exc)
        return ""
    if isinstance(res, dict):
        return str(res.get("session_id") or res.get("stream_id") or "")
    return str(getattr(res, "session_id", "") or "")


async def upload_file_via_adapter(
    ctx: Any, path: Path, *, user_id: str = "", group_id: str = ""
) -> tuple[bool, str]:
    """用适配器的上传动作发文件。

    OneBot v11 标准模式不接受 file 消息段，但 OpenQQ/NapCat 都实现了
    upload_private_file / upload_group_file 动作，文件走动作不受段白名单限制。
    """
    if group_id:
        action = "adapter.napcat.file.upload_group_file"
        params = {"group_id": str(group_id), "file": str(path), "name": path.name}
    elif user_id:
        action = "adapter.napcat.file.upload_private_file"
        params = {"user_id": str(user_id), "file": str(path), "name": path.name}
    else:
        return False, "缺少 user_id / group_id"
    try:
        result = await ctx.api.call(action, params=params)
    except Exception as exc:  # noqa: BLE001
        return False, f"调用 {action} 异常：{exc}"
    if not isinstance(result, dict):
        return False, f"{action} 返回异常：{result!r}"
    if str(result.get("status") or "").lower() == "ok":
        return True, ""
    return False, str(result.get("message") or result.get("wording") or result)


async def deliver(
    ctx: Any,
    path: Path,
    mime: str,
    *,
    auto_send: bool = True,
    stream_id: str = "",
    user_id: str = "",
    group_id: str = "",
    platform: str = "qq",
) -> str:
    """把生成好的文件发送到当前会话。

    图片走 send.image 能力（image 消息段）；其他文件走适配器的 upload_* 动作；
    files.send 会发 file 段，OneBot v11 标准模式不接受，只作为最后兜底。
    """
    if not auto_send:
        return f"已生成：{path}（未发送）"

    if str(mime).startswith("image/"):
        sid = await resolve_stream_id(
            ctx, stream_id=stream_id, user_id=user_id, group_id=group_id, platform=platform
        )
        if sid:
            try:
                payload = base64.b64encode(path.read_bytes()).decode("ascii")
                logger.info(
                    "[deliver] send.image 准备发送 %s（原始 %dKB / base64 %dKB）stream=%s",
                    path.name, len(path.read_bytes()) // 1024, len(payload) // 1024, sid,
                )
                result = await ctx.call_capability("send.image", image_base64=payload, stream_id=sid)
                ok, detail = True, ""
                if isinstance(result, dict):
                    ok = bool(result.get("sent", result.get("success", True)))
                    detail = str(result.get("error") or result.get("message") or "")
                elif result is False or result is None:
                    ok, detail = False, f"能力返回 {result!r}"
                if ok:
                    logger.info("[deliver] send.image 成功 %s", path.name)
                    return f"已生成并发给你了：{path.name}"
                logger.warning("[deliver] send.image 失败 %s：%s", path.name, detail)
                return f"已生成但发送失败（{detail or '宿主未返回原因'}），不要告诉用户已经画好了：{path}"
            except Exception as exc:  # noqa: BLE001
                logger.warning("[deliver] send.image 异常 %s：%s，退回文件通道", path.name, exc)
        else:
            logger.warning("拿不到 stream_id，图 %s 只能走文件通道", path.name)

    if user_id or group_id:
        ok, err = await upload_file_via_adapter(ctx, path, user_id=user_id, group_id=group_id)
        if ok:
            logger.info("[deliver] 文件已通过 upload 动作发送 %s", path.name)
            return f"已生成并发给你了：{path.name}"
        logger.warning("[deliver] upload 动作失败 %s：%s，退回 files.send", path.name, err)

    try:
        info = await ctx.files.upload(path, name=path.name, mime_type=mime)
        ref = ""
        if isinstance(info, dict):
            ref = str(info.get("file_ref") or info.get("ref") or info.get("file_key") or "")
        if not ref:
            return f"已生成，但上传没拿到引用：{path}"
        result = await ctx.files.send(ref)
        detail = result if isinstance(result, dict) else {}
        status = str(detail.get("status") or "").lower()
        if status in ("failed", "fail", "error"):
            err = str(detail.get("error") or detail.get("message") or status)
            logger.warning("发送失败 %s：%s", path.name, err)
            return f"已生成但发送失败（{err}），不要告诉用户已经画好了：{path}"
        if status == "unknown":
            return f"已发送但结果未知（不要重发）：{path.name}"
        return f"已生成并发给你了：{path.name}"
    except Exception as exc:  # noqa: BLE001
        logger.warning("发送失败 %s：%s", path.name, exc)
        return f"已生成但发送失败（{exc}），不要告诉用户已经画好了：{path}"


def unpack_message(payload: Any) -> dict[str, Any]:
    """把 hook 收到的 message 统一成 dict。

    宿主在不同 hook 上传的形态可能不同：dict / JSON 字符串 / list。
    所有 hook 入口都应先过这一层，避免 'str' object has no attribute 'get'。
    """
    import json as _json

    data: Any = payload
    for _ in range(3):
        if isinstance(data, str):
            try:
                data = _json.loads(data)
                continue
            except Exception:  # noqa: BLE001
                return {}
        break
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                return item
        return {}
    return data if isinstance(data, dict) else {}


def _seg_data(seg: dict[str, Any]) -> dict[str, Any]:
    """消息段的 data 可能是 dict 也可能是裸字符串，统一成 dict。"""
    data: Any = seg.get("data")
    if isinstance(data, dict):
        return data
    if data is None:
        return {}
    return {"text": str(data)}


def segments_of(message: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    """取消息段列表，自动兼容「JSON 字符串 / dict / list」三种形态。"""
    import json as _json

    for key in keys or ("raw_message", "message", "segments"):
        segs: Any = message.get(key)
        if isinstance(segs, str):
            try:
                segs = _json.loads(segs)
            except Exception:  # noqa: BLE001
                continue
        if isinstance(segs, dict):
            return [segs]
        if isinstance(segs, list):
            return [x for x in segs if isinstance(x, dict)]
    return []


def plain_text(message: dict[str, Any]) -> str:
    """从消息里拼出纯文本（只取 text 段）。"""
    parts: list[str] = []
    for seg in segments_of(message):
        if str(seg.get("type") or "") == "text":
            parts.append(str(_seg_data(seg).get("text") or ""))
    return " ".join(p.strip() for p in parts if p.strip()).strip()
