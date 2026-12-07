# -*- coding: utf-8 -*-
"""语音实现（从 dyf_voice_reply 原样搬来，作为 VoiceMixin 供 dyf_media 继承）。

逻辑一行没改：TTS 合成、分段预算、码类跳过、引用跳过、会话级决策缓存都在原来的位置。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import random
import re
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0.0"

_PLUGIN_DIR = Path(__file__).resolve().parent
_CONFIG_PATH = _PLUGIN_DIR / "config.toml"

# Host 出站发送 Hook：可改写 message 字典，且不会 abort 发送。
_HOOK_BEFORE_SEND = "send_service.before_send"

# 允许与语音共存的非文本段：原样保留（例如回复引用、@、原生表情）。
_PRESERVED_SEGMENT_TYPES = {"at", "reply", "face"}

# 出现这些段说明这条消息已经是富媒体，直接跳过不做语音替换。
_SKIP_SEGMENT_TYPES = {"voice", "record", "forward", "node", "file", "video", "music", "json", "xml"}

# 句末切分：保留标点，方便语音停顿自然。
_SENTENCE_PATTERN = re.compile(r"[^。！？!?；;…\n~～]*[。！？!?；;…\n~～]+|[^。！？!?；;…\n~～]+")

# 次级切分：单句超长时按逗号等小停顿再断。
_CLAUSE_PATTERN = re.compile(r"[^，,、：:—\s]*[，,、：:—\s]+|[^，,、：:—\s]+")

# 码类字符串：兑换码/卡号/密钥/长数字，念出来也没法用
_CODE_LIKE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_\-]{7,}"   # 8 位以上字母数字（可含 _ -）
    r"|\d{4}(?:[ -]\d{4}){2,}"           # 分组空格的卡号：6221 8069 0002 2838 786
    r"|\d{9,}"                        # 9 位以上纯数字（卡号/学号）
    r"|[A-Za-z0-9]{4,}(?:[-_][A-Za-z0-9]{4,}){2,}"
)


# --- 默认配置（与 config.toml 保持一致，config.toml 缺字段时用这里的值兜底）---

_DEFAULT_CONFIG: dict[str, Any] = {
    "enable": {
        "enabled": True,
        "probability": 0.25,
        "decision_ttl_seconds": 180,
        "debug": False,
    },
    "tts": {
        "server": "http://127.0.0.1:9880",
        "profile": "hxt-pt",
        "voices_json": "D:/AI/tts-service/voices.json",
        "gptsovits_root": "D:/AI/GPT-SoVITS-v2pro",
        "speed_factor": 1.0,
        "media_type": "wav",
        "http_timeout_seconds": 90,
        "pin_on_load": True,
    },
    "length": {
        "chars_per_second": 5.0,
        "single_segment_max_seconds": 20.0,
        "total_max_seconds": 60.0,
        "min_chars": 2,
        "max_chars": 400,
    },
    "filter": {
        "platforms": ["qq"],
        "scopes": [],
        "group_allowlist": [],
        "group_blocklist": [],
        "user_allowlist": [],
        "user_blocklist": [],
        "skip_if_non_text_component": True,
        "skip_when_quote": True,
        "skip_when_contains_code": True,
    },
}


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """把 override 递归覆盖到 base 上，返回新字典。"""
    result: dict[str, Any] = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base.items()}
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = _deep_merge(result[key], value)  # type: ignore[arg-type]
        else:
            result[key] = value
    return result


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _to_float(value: Any, default: float, lo: float | None = None, hi: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        result = default
    if lo is not None:
        result = max(lo, result)
    if hi is not None:
        result = min(hi, result)
    return result


def _to_int(value: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    if lo is not None:
        result = max(lo, result)
    if hi is not None:
        result = min(hi, result)
    return result


def _to_str_list(value: Any) -> list[str]:
    """把群号/QQ 号列表归一化成去空白的字符串列表（TOML 里裸数字很常见）。"""
    if value is None:
        return []
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    for item in value:
        if item is None or isinstance(item, bool):
            continue
        text = str(item).strip()
        if text:
            result.append(text)
    return result


# --- HTTP / 音频小工具 ---


def _http_request(url: str, *, payload: Any = None, timeout: float = 60.0) -> bytes:
    """同步发一个 HTTP 请求，payload 非 None 时按 JSON POST。返回响应体字节。"""
    body: bytes | None = None
    headers: dict[str, str] = {}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
    # 本机 TTS 服务，绝不能走系统/环境里的代理：代理一旦失效会报 WinError 10061
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        detail = b""
        try:
            detail = exc.read()
        except Exception:  # noqa: BLE001 - 只是尽力取错误体
            pass
        raise RuntimeError(
            f"HTTP {exc.code} {url} -> {detail[:300].decode('utf-8', 'replace')}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连接失败 {url} -> {exc.reason}") from exc


def _wav_duration(data: bytes) -> float:
    """读 wav 头部算时长；解析失败返回 0。"""
    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            rate = float(handle.getframerate() or 0)
            if rate <= 0:
                return 0.0
            return float(handle.getnframes()) / rate
    except Exception:  # noqa: BLE001 - 非 wav 或头部异常
        return 0.0


_URL_PATTERN = re.compile(r"https?://\S+")
_MARKUP_PATTERN = re.compile(r"[*_`#>|~^]")


def _sanitize_for_tts(text: str) -> str:
    """把正文清洗成 GPT-SoVITS 能安全吃掉的中文纯文本。

    api_v2.py 内部有按系统代码页（GBK）编码的打印/日志路径，正文里出现 emoji
    这类 GBK 编不了的字符时它会直接返回 400（实测 ``'gbk' codec can't encode
    character '\\U0001f605'``），所以这里先把这类字符剔掉——反正语音也读不出 emoji。
    顺带去掉链接与 markdown 记号，避免念出「https 冒号斜杠斜杠」。
    """
    buffered: list[str] = []
    for char in text:
        if char in "\r\n\t":
            buffered.append(" ")
            continue
        try:
            char.encode("gbk")
        except UnicodeEncodeError:
            continue
        buffered.append(char)
    cleaned = "".join(buffered)
    cleaned = _URL_PATTERN.sub("", cleaned)
    cleaned = _MARKUP_PATTERN.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _split_sentences(text: str) -> list[str]:
    """按句末标点切句，保留标点。"""
    return [piece for piece in (m.group(0).strip() for m in _SENTENCE_PATTERN.finditer(text)) if piece]


def _split_long_piece(piece: str, limit: int) -> list[str]:
    """把超过 limit 字的长句按次级停顿（逗号等）再切，必要时硬切。"""
    if limit <= 0 or len(piece) <= limit:
        return [piece]
    chunks: list[str] = []
    buffer = ""
    for match in _CLAUSE_PATTERN.finditer(piece):
        clause = match.group(0)
        if buffer and len(buffer) + len(clause) > limit:
            chunks.append(buffer)
            buffer = clause
        else:
            buffer += clause
    if buffer:
        chunks.append(buffer)

    result: list[str] = []
    for chunk in chunks:
        while len(chunk) > limit:
            result.append(chunk[:limit])
            chunk = chunk[limit:]
        if chunk:
            result.append(chunk)
    return result


def _select_voice_text(text: str, *, budget_chars: int, piece_limit: int) -> tuple[str, str]:
    """按字符预算挑出要说出来的部分，返回 (语音文本, 剩余文本)。"""
    pieces: list[str] = []
    for sentence in _split_sentences(text):
        pieces.extend(_split_long_piece(sentence, piece_limit))
    if not pieces:
        return "", text.strip()

    voice_parts: list[str] = []
    used = 0
    consumed = 0
    for index, piece in enumerate(pieces):
        if voice_parts and used + len(piece) > budget_chars:
            break
        voice_parts.append(piece)
        used += len(piece)
        consumed = index + 1

    voice_text = "".join(voice_parts).strip()
    leftover = "".join(pieces[consumed:]).strip()
    return voice_text, leftover


def _extract_group_id(message: Mapping[str, Any]) -> str:
    info = message.get("message_info")
    if isinstance(info, Mapping):
        group_info = info.get("group_info")
        if isinstance(group_info, Mapping):
            group_id = str(group_info.get("group_id") or "").strip()
            if group_id:
                return group_id
    return str(message.get("group_id") or "").strip()


def _extract_user_id(message: Mapping[str, Any]) -> str:
    info = message.get("message_info")
    if isinstance(info, Mapping):
        user_info = info.get("user_info")
        if isinstance(user_info, Mapping):
            user_id = str(user_info.get("user_id") or "").strip()
            if user_id:
                return user_id
    return ""


# --- 配置模型（WebUI 用；TOML 段落名 = 这里的分组字段名）---


class PluginMetaSection(PluginConfigBase):
    """插件元信息节（Host 靠 plugin.config_version 做配置结构升级）。"""

    __ui_label__ = "插件信息"

    config_version: str = Field(
        default=CONFIG_SCHEMA_VERSION, description="配置结构版本，只有增删配置字段时才需要上调"
    )
    enabled: bool = Field(default=True, description="插件总开关：关闭后 Host 直接不激活本插件")


class EnableSection(PluginConfigBase):
    """总开关与触发概率。"""

    __ui_label__ = "开关与概率"

    enabled: bool = Field(default=True, description="总开关：关闭后插件完全不改动出站消息")
    decision_ttl_seconds: int = Field(
        default=180, ge=0, le=3600, description="同一次回复内复用语音决定的有效期（秒）"
    )
    probability: float = Field(
        default=0.25, ge=0.0, le=1.0, description="每条文字回复被转成语音的概率（0 ~ 1）"
    )
    debug: bool = Field(default=False, description="打开后把每次判定结果写进日志，便于调试")


class TTSSection(PluginConfigBase):
    """GPT-SoVITS 合成参数。"""

    __ui_label__ = "语音合成"

    server: str = Field(default="http://127.0.0.1:9880", description="GPT-SoVITS api_v2.py 服务地址")
    profile: str = Field(default="hxt-pt", description="voices.json 里的音色档案名")
    voices_json: str = Field(
        default="D:/AI/tts-service/voices.json", description="音色档案文件路径（say.py 与本插件共用）"
    )
    gptsovits_root: str = Field(default="D:/AI/GPT-SoVITS-v2pro", description="GPT-SoVITS 安装根目录")
    speed_factor: float = Field(default=1.0, ge=0.5, le=2.0, description="语速倍率")
    media_type: str = Field(default="wav", description="合成输出格式：wav / ogg / aac")
    http_timeout_seconds: float = Field(
        default=90.0, ge=5.0, le=600.0, description="单次合成 HTTP 超时（秒）"
    )
    pin_on_load: bool = Field(default=True, description="插件加载时预置一次音色权重")


class LengthSection(PluginConfigBase):
    """语音长度策略。"""

    __ui_label__ = "长度策略"

    chars_per_second: float = Field(
        default=5.0, ge=1.0, le=20.0, description="中文语速估算：每秒几个字（实测 hxt ≈ 5.1）"
    )
    single_segment_max_seconds: float = Field(
        default=20.0, ge=3.0, le=120.0, description="单条语音建议上限（秒），超长句在此处断开"
    )
    total_max_seconds: float = Field(
        default=60.0, ge=3.0, le=120.0, description="整条语音硬上限（秒），超出部分降级为文字"
    )
    min_chars: int = Field(default=2, ge=1, le=50, description="少于这么多字不做语音")
    max_chars: int = Field(default=400, ge=10, le=4000, description="超过这么多字直接放弃转语音")


class FilterSection(PluginConfigBase):
    """哪些消息允许转语音。"""

    __ui_label__ = "过滤条件"

    platforms: list[str] = Field(default_factory=lambda: ["qq"], description="只处理这些平台")
    scopes: list[str] = Field(
        default_factory=list, description="留空 = 群聊与私聊都处理；可填 group / private"
    )
    group_allowlist: list[str] = Field(default_factory=list, description="群白名单，非空时只放行这些群")
    group_blocklist: list[str] = Field(default_factory=list, description="群黑名单，永不转语音")
    user_allowlist: list[str] = Field(default_factory=list, description="用户白名单（私聊）")
    user_blocklist: list[str] = Field(default_factory=list, description="用户黑名单（私聊）")
    skip_if_non_text_component: bool = Field(
        default=True, description="消息里带图片/文件等段时整条跳过"
    )
    skip_when_quote: bool = Field(
        default=True,
        description="带引用的消息不做语音替换：引用+语音一起发在 QQ 里会变成空消息"
    )
    skip_when_contains_code: bool = Field(
        default=True,
        description="正文含兑换码/卡号/密钥/长数字等码类字符串时不做语音（念出来没法用）"
    )


class VoiceReplyConfig(PluginConfigBase):
    """语音回复插件完整配置。"""

    plugin: PluginMetaSection = Field(default_factory=PluginMetaSection)
    enable: EnableSection = Field(default_factory=EnableSection)
    tts: TTSSection = Field(default_factory=TTSSection)
    length: LengthSection = Field(default_factory=LengthSection)
    filter: FilterSection = Field(default_factory=FilterSection)


def _normalize_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """把 TOML / WebUI 传来的配置字典归一化成插件内部使用的扁平结构。"""
    merged = _deep_merge(_DEFAULT_CONFIG, raw or {})
    enable = merged["enable"]
    length = merged["length"]
    tts = merged["tts"]
    flt = merged["filter"]

    enable["enabled"] = _to_bool(enable.get("enabled"), True)
    enable["probability"] = _to_float(enable.get("probability"), 0.25, 0.0, 1.0)
    enable["decision_ttl_seconds"] = _to_float(enable.get("decision_ttl_seconds"), 180.0, 0.0, 3600.0)
    enable["debug"] = _to_bool(enable.get("debug"), False)

    length["chars_per_second"] = _to_float(length.get("chars_per_second"), 5.0, 1.0, 20.0)
    length["single_segment_max_seconds"] = _to_float(
        length.get("single_segment_max_seconds"), 20.0, 3.0, 120.0
    )
    length["total_max_seconds"] = _to_float(length.get("total_max_seconds"), 60.0, 3.0, 120.0)
    length["min_chars"] = _to_int(length.get("min_chars"), 2, 1, 50)
    length["max_chars"] = _to_int(length.get("max_chars"), 400, 10, 4000)

    tts["speed_factor"] = _to_float(tts.get("speed_factor"), 1.0, 0.5, 2.0)
    tts["http_timeout_seconds"] = _to_float(tts.get("http_timeout_seconds"), 90.0, 5.0, 600.0)
    tts["pin_on_load"] = _to_bool(tts.get("pin_on_load"), True)
    tts["server"] = str(tts.get("server") or "").rstrip("/")
    tts["profile"] = str(tts.get("profile") or "").strip()
    tts["media_type"] = str(tts.get("media_type") or "wav").strip().lower()
    tts["voices_json"] = str(tts.get("voices_json") or "").strip()
    tts["gptsovits_root"] = str(tts.get("gptsovits_root") or "").strip()

    flt["platforms"] = [p.lower() for p in _to_str_list(flt.get("platforms"))]
    flt["scopes"] = [s.lower() for s in _to_str_list(flt.get("scopes"))]
    flt["group_allowlist"] = _to_str_list(flt.get("group_allowlist"))
    flt["group_blocklist"] = _to_str_list(flt.get("group_blocklist"))
    flt["user_allowlist"] = _to_str_list(flt.get("user_allowlist"))
    flt["user_blocklist"] = _to_str_list(flt.get("user_blocklist"))
    flt["skip_if_non_text_component"] = _to_bool(flt.get("skip_if_non_text_component"), True)
    flt["skip_when_quote"] = _to_bool(flt.get("skip_when_quote"), True)
    flt["skip_when_contains_code"] = _to_bool(flt.get("skip_when_contains_code"), True)

    return merged


# --- 主插件 ---


class VoiceMixin:
    """按概率把文字回复替换成 GPT-SoVITS 语音的插件主类。"""


    def _should_skip_structured(self, text: str) -> tuple[bool, str]:
        """结构化文本（状态卡片、多行清单）不转语音：TTS 念出来很难听。"""
        body = (text or "").strip()
        if not body:
            return False, ""
        if "【机器人状态】" in body or "机器人状态" in body:
            return True, "status_card"
        marks = body.count("✅") + body.count("❌") + body.count("📋") + body.count("🧠")
        if marks >= 3:
            return True, "status_marks"
        if len(body.splitlines()) >= 4:
            return True, "too_many_lines"
        return False, ""

    def _relay_suppressed(self, stream_id: str) -> bool:
        """跨群代发（dyf.cross_chat）触发的这一轮，强制纯文字，不转语音。"""
        if not stream_id:
            return False
        try:
            path = Path(r"C:\Users\YOUR_NAME\Desktop\UESTC\Agent\日程\voice_suppress.json")
            if not path.exists():
                return False
            mtime = path.stat().st_mtime
            if getattr(self, "_suppress_mtime", -1.0) != mtime:
                try:
                    self._suppress_map = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    self._suppress_map = {}
                self._suppress_mtime = mtime
            data = getattr(self, "_suppress_map", {}) or {}
            now = time.time()
            key = str(stream_id)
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

    def __init__(self) -> None:
        super().__init__()
        # stream_id -> (时间戳, 是否转语音)：同一次回复的多段保持一致
        self._decisions: dict[str, tuple[float, bool]] = {}
        self._config: dict[str, Any] = _deep_merge(_DEFAULT_CONFIG, {})
        self._config_mtime: float = -1.0
        self._voices_mtime: float = -1.0
        self._voices: dict[str, Any] = {}
        self._pinned_key: str = ""
        self._pin_lock = asyncio.Lock()

    # ----- 生命周期 -----

    async def voice_on_load(self) -> None:
        self._load_config(force=True)
        tts = self._config["tts"]
        logger.info(
            "[voice_reply] 已加载 v%s：probability=%s profile=%s server=%s",
            PLUGIN_VERSION,
            self._config["enable"]["probability"],
            tts["profile"],
            tts["server"],
        )
        if _to_bool(tts.get("pin_on_load"), True):
            try:
                await asyncio.to_thread(self._pin_weights, True)
            except Exception as exc:  # noqa: BLE001 - 载入阶段不因 TTS 掉线而失败
                logger.warning("[voice_reply] 预置 GPT-SoVITS 权重失败（发送时会重试）：%s", exc)

    async def voice_on_unload(self) -> None:
        logger.info("[voice_reply] 插件已卸载")

    async def voice_on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        """配置热更新通知。

        配置以插件目录下的 config.toml 为准（Host 的 WebUI 也会写这个文件）；这里优先用
        Host 直接传进来的解析结果，拿不到时回落成重新读文件。
        """
        del version
        if scope == "self" and isinstance(config_data, dict) and config_data:
            self._config = _normalize_config(config_data)
            self._config_mtime = -1.0
            logger.info(
                "[voice_reply] 配置已热更新：probability=%s profile=%s",
                self._config["enable"]["probability"],
                self._config["tts"]["profile"],
            )
            return
        logger.info("[voice_reply] 收到 %s 范围配置更新，重新读取 config.toml", scope)
        self._load_config(force=True)

    # ----- 配置 -----

    def _load_config(self, force: bool = False) -> dict[str, Any]:
        """按 mtime 热加载 config.toml，失败时沿用上一份可用配置。"""
        try:
            mtime = _CONFIG_PATH.stat().st_mtime
        except OSError:
            if not force and self._config:
                return self._config
            logger.warning("[voice_reply] 未找到 %s，使用内置默认配置", _CONFIG_PATH)
            return self._config

        if not force and mtime == self._config_mtime:
            return self._config

        try:
            with _CONFIG_PATH.open("rb") as handle:
                raw = tomllib.load(handle)
        except Exception as exc:  # noqa: BLE001 - 配置写坏不该打断发送
            logger.error("[voice_reply] 解析 config.toml 失败，沿用上一份配置：%s", exc)
            return self._config

        self._config = _normalize_config(raw)
        self._config_mtime = mtime
        return self._config

    # ----- 音色档案（复用 tts-service/voices.json） -----

    def _resolve_profile(self) -> dict[str, str] | None:
        """取当前音色档案并把相对路径解析成绝对路径。"""
        tts = self._config["tts"]
        path_text = tts.get("voices_json") or ""
        if not path_text:
            logger.error("[voice_reply] tts.voices_json 未配置")
            return None

        path = Path(path_text)
        try:
            mtime = path.stat().st_mtime
            if mtime != self._voices_mtime or not self._voices:
                with path.open(encoding="utf-8-sig") as handle:
                    self._voices = json.load(handle)
                self._voices_mtime = mtime
        except Exception as exc:  # noqa: BLE001 - 档案读不到就跳过本次语音
            logger.error("[voice_reply] 读取 %s 失败：%s", path, exc)
            return None

        profiles = self._voices.get("profiles") or {}
        name = tts.get("profile") or self._voices.get("default_profile") or ""
        profile = profiles.get(name)
        if not isinstance(profile, Mapping):
            logger.error("[voice_reply] voices.json 里没有音色档案 %r（可用：%s）", name, list(profiles))
            return None

        root = Path(tts.get("gptsovits_root") or ".")

        def _abs(value: Any) -> str:
            raw = str(value or "").strip()
            if not raw:
                return ""
            candidate = Path(raw.replace("/", str(Path("/"))))
            if candidate.is_absolute():
                return str(candidate)
            return str((root / raw.replace("/", str(Path("/")))).resolve())

        return {
            "name": name,
            "gpt_weights": _abs(profile.get("gpt_weights")),
            "sovits_weights": _abs(profile.get("sovits_weights")),
            "ref_audio": _abs(profile.get("ref_audio")),
            "prompt_text": str(profile.get("prompt_text") or ""),
            "prompt_lang": str(profile.get("prompt_lang") or "zh"),
            "text_lang": str(profile.get("text_lang") or "zh"),
        }

    # ----- TTS -----

    def _pin_weights(self, force: bool = False) -> None:
        """幂等切换 GPT-SoVITS 权重（同步实现，调用方负责丢线程）。"""
        tts = self._config["tts"]
        profile = self._resolve_profile()
        if profile is None:
            raise RuntimeError("音色档案不可用")
        key = f"{profile['gpt_weights']}|{profile['sovits_weights']}"
        if not force and key == self._pinned_key:
            return

        server = tts["server"]
        for endpoint, weights in (
            ("/set_gpt_weights", profile["gpt_weights"]),
            ("/set_sovits_weights", profile["sovits_weights"]),
        ):
            query = urllib.parse.urlencode({"weights_path": weights})
            _http_request(f"{server}{endpoint}?{query}", timeout=300.0)
        self._pinned_key = key
        logger.info(
            "[voice_reply] GPT-SoVITS 权重已切到 %s（%s / %s）",
            profile["name"],
            Path(profile["gpt_weights"]).name,
            Path(profile["sovits_weights"]).name,
        )

    async def _synthesize(self, text: str) -> tuple[bytes, float]:
        """调用 GPT-SoVITS /tts 合成，返回 (音频字节, 时长秒)。"""
        tts = self._config["tts"]
        profile = self._resolve_profile()
        if profile is None:
            return b"", 0.0

        async with self._pin_lock:
            if self._pinned_key == "":
                await asyncio.to_thread(self._pin_weights, False)

        payload = {
            "text": text,
            "text_lang": profile["text_lang"],
            "ref_audio_path": profile["ref_audio"],
            "prompt_text": profile["prompt_text"],
            "prompt_lang": profile["prompt_lang"],
            "text_split_method": "cut5",
            "media_type": tts["media_type"],
            "streaming_mode": False,
            "speed_factor": tts["speed_factor"],
        }
        url = f"{tts['server']}/tts"
        timeout = tts["http_timeout_seconds"]

        started = time.perf_counter()
        try:
            audio = await asyncio.to_thread(_http_request, url, payload=payload, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - 权重可能被人切过，重设一次再试
            if "HTTP 4" in str(exc):
                # 400/422 这类是文本本身有问题（清洗漏网），重设权重也没用，直接降级。
                logger.error("[voice_reply] 语音合成被服务端拒绝，本条降级为文字：%s", exc)
                return b"", 0.0
            logger.warning("[voice_reply] 首次合成失败，重设权重后重试：%s", exc)
            try:
                await asyncio.to_thread(self._pin_weights, True)
                audio = await asyncio.to_thread(_http_request, url, payload=payload, timeout=timeout)
            except Exception as exc2:  # noqa: BLE001
                logger.error("[voice_reply] 语音合成失败，本条降级为文字：%s", exc2)
                return b"", 0.0

        if not audio or len(audio) < 512:
            logger.error("[voice_reply] 合成返回空音频（%d 字节）", len(audio or b""))
            return b"", 0.0

        duration = _wav_duration(audio) if tts["media_type"] == "wav" else 0.0
        if duration <= 0:
            # 非 wav 或头部异常时按字速估算，只用于日志与上限判断。
            duration = len(text) / max(1.0, self._config["length"]["chars_per_second"])
        logger.info(
            "[voice_reply] 合成完成：%d 字 -> %.2fs 音频 %.0f KB，耗时 %.2fs",
            len(text),
            duration,
            len(audio) / 1024.0,
            time.perf_counter() - started,
        )
        return audio, duration

    # ----- 文本 -> 语音的消息改写 -----

    async def _maybe_convert(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """命中概率时返回改写后的消息字典；否则返回 None。"""
        cfg = self._load_config()
        enable = cfg["enable"]
        flt = cfg["filter"]
        length = cfg["length"]
        debug = enable["debug"]

        if not enable["enabled"]:
            return None

        platform = str(message.get("platform") or "").strip().lower()
        if flt["platforms"] and platform not in flt["platforms"]:
            return None
        if message.get("is_command") or message.get("is_notify"):
            return None

        scope = str(message.get("scope") or "").strip().lower()
        if flt["scopes"] and scope not in flt["scopes"]:
            return None

        group_id = _extract_group_id(message)
        user_id = _extract_user_id(message)
        if group_id and group_id in flt["group_blocklist"]:
            return None
        if flt["group_allowlist"] and group_id not in flt["group_allowlist"]:
            return None
        if user_id and user_id in flt["user_blocklist"]:
            return None
        if flt["user_allowlist"] and user_id not in flt["user_allowlist"]:
            return None

        raw = message.get("raw_message")
        if not isinstance(raw, list) or not raw:
            return None

        text_parts: list[str] = []
        for component in raw:
            if not isinstance(component, Mapping):
                continue
            ctype = str(component.get("type") or "").strip().lower()
            if ctype == "reply" and flt.get("skip_when_quote", True):
                if debug:
                    logger.info("[voice_reply] 跳过：消息带引用段")
                return None
            if ctype in _SKIP_SEGMENT_TYPES:
                if debug:
                    logger.info("[voice_reply] 跳过：消息含 %s 段", ctype)
                return None
            if ctype == "text":
                text_parts.append(str(component.get("data") or ""))
            elif ctype not in _PRESERVED_SEGMENT_TYPES and flt["skip_if_non_text_component"]:
                if debug:
                    logger.info("[voice_reply] 跳过：消息含未支持的 %s 段", ctype)
                return None

        text = "".join(text_parts).strip()
        if not text:
            return None
        if len(text) < length["min_chars"]:
            if debug:
                logger.info("[voice_reply] 跳过：文本过短（%d 字）", len(text))
            return None
        if len(text) > length["max_chars"]:
            if debug:
                logger.info("[voice_reply] 跳过：文本过长（%d 字 > %d）", len(text), length["max_chars"])
            return None

        if flt.get("skip_when_contains_code", True):
            codes = _CODE_LIKE.findall(text)
            if codes:
                logger.info(
                    "[voice_reply] 跳过：正文含码类字符串 %d 处（如 %s），改发文字",
                    len(codes),
                    codes[0][:16],
                )
                return None

        # 同一次回复可能被拆成多条消息发送；逐条独立掷骰会出现「一句语音一句文字」的割裂，
        # 所以按会话在一段时间内复用同一个决定（参考 gpt-sovits-voice-plugin 的做法）。
        skip, why = self._should_skip_structured(text)
        if skip:
            logger.info("[voice_reply] 结构化文本跳过语音：%s | %s", why, text[:30])
            return None

        probability = enable["probability"]
        ttl = float(enable.get("decision_ttl_seconds") or 180)
        session_key = str(message.get("session_id") or message.get("message_id") or "")
        if self._relay_suppressed(session_key):
            logger.info("[voice_reply] 跳过：该会话由跨群代发触发，强制纯文字 | %s", text[:30])
            return None
        now = time.monotonic()
        cached = self._decisions.get(session_key)
        if cached and (now - cached[0]) <= ttl:
            decided, roll = cached[1], 0.0
            if debug:
                logger.info("[voice_reply] 复用本次会话的语音决定：%s", "转语音" if decided else "不转")
        else:
            roll = random.random()
            decided = roll < probability
            if session_key:
                self._decisions[session_key] = (now, decided)
                if len(self._decisions) > 200:
                    for key in list(self._decisions)[:100]:
                        self._decisions.pop(key, None)
            if debug:
                logger.info(
                    "[voice_reply] 新决定 roll=%.3f prob=%.2f -> %s",
                    roll, probability, "转语音" if decided else "不转",
                )
        if not decided:
            if debug:
                logger.info("[voice_reply] 本轮不转语音：%s", text[:40])
            return None
        logger.info("[voice_reply] 转语音（roll=%.3f, prob=%.2f）：%s", roll, probability, text[:40])

        cps = length["chars_per_second"]
        budget_chars = max(1, int(length["total_max_seconds"] * cps))
        piece_limit = max(1, int(min(length["single_segment_max_seconds"], length["total_max_seconds"]) * cps))
        voice_text, leftover = _select_voice_text(text, budget_chars=budget_chars, piece_limit=piece_limit)
        if not voice_text:
            return None

        raw_len = len(voice_text)
        voice_text = _sanitize_for_tts(voice_text)
        if raw_len != len(voice_text):
            logger.info(
                "[voice_reply] 已剔除 %d 个无法合成的字符（emoji/链接/标记），剩 %d 字",
                raw_len - len(voice_text),
                len(voice_text),
            )
        if len(voice_text) < length["min_chars"]:
            logger.info("[voice_reply] 清洗后文本太短，本条按原文发送")
            return None

        audio, duration = await self._synthesize(voice_text)
        if not audio:
            return None
        if duration > length["total_max_seconds"] + 1.0:
            logger.warning(
                "[voice_reply] 语音 %.1fs 超过硬上限 %.1fs，本条降级为文字",
                duration,
                length["total_max_seconds"],
            )
            return None

        voice_component = {
            "type": "voice",
            "data": "",
            "hash": hashlib.sha256(audio).hexdigest(),
            "binary_data_base64": base64.b64encode(audio).decode("ascii"),
        }

        new_raw: list[Any] = []
        inserted = False
        for component in raw:
            if isinstance(component, Mapping) and str(component.get("type") or "").strip().lower() == "text":
                if not inserted:
                    new_raw.append(voice_component)
                    inserted = True
                continue
            new_raw.append(component)
        if not inserted:
            return None
        if leftover:
            new_raw.append({"type": "text", "data": leftover})
            logger.info("[voice_reply] 超出语音上限的 %d 字已降级为文本段", len(leftover))

        new_message = dict(message)
        new_message["raw_message"] = new_raw
        logger.info(
            "[voice_reply] 已把 %d 字替换为语音（%.2fs，%d KB），会话 %s",
            len(voice_text),
            duration,
            len(audio) // 1024,
            message.get("session_id") or "",
        )
        return new_message

    # ----- Hook 入口 -----

    @HookHandler(
        _HOOK_BEFORE_SEND,
        name="voice_reply_before_send",
        description="按配置概率把出站文字回复替换成 GPT-SoVITS 语音段",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        # 合成是同步等 GPU 的重活：20s 音频在本机能耗数秒，60s 音频要更久，
        # 因此显式放宽到 150s（HookSpec 默认只有 5s，会直接把语音截断成超时）。
        timeout_ms=150000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_before_send(self, message: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        """send_service.before_send：返回 modified_kwargs 即可改写本次出站消息。"""
        if not isinstance(message, dict):
            return None
        try:
            # 引用回复（set_reply=True）一律不转语音：QQ 里"引用+语音"会渲染成空消息
            self._load_config()
            if (self._config.get("filter") or {}).get("skip_when_quote", True):
                reply_flag = kwargs.get("set_reply")
                if reply_flag:
                    logger.info("[voice_reply] 跳过：本条是引用回复（set_reply=True）")
                    return None
            mutated = await self._maybe_convert(message)
        except Exception as exc:  # noqa: BLE001 - 任何异常都不能打断正常发送
            logger.exception("[voice_reply] 语音替换异常，本次按原文发送：%s", exc)
            return None
        if mutated is None:
            return None

        new_kwargs = dict(kwargs)
        new_kwargs["message"] = mutated
        return {"action": "continue", "modified_kwargs": new_kwargs}

