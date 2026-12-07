# -*- coding: utf-8 -*-
"""全局记忆插件：确定性记住 + 跨群无条件注入。

为什么不用原生记忆：原生是后台异步抽取（分钟级），且"记住"只是模型口头答应，
不会立即入库 —— 实测 14:45 说"记住班长是万哲峰"，14:46 问就答不出来。

设计：
- 写入：白名单用户说「记住/记一下/别忘了」→ 立刻追加到 Agent\\记忆\\记忆.jsonl（不依赖模型）
- 检索：每条入站消息都做一次关键词匹配（含日期/人名/主题），命中就注入 planner/replyer，
  不区分群和私聊 —— 这就是"全局"。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import (
    ErrorPolicy,
    HookMode,
    HookOrder,
    ToolParameterInfo,
    ToolParamType,
)

_PLUGIN_DIR = Path(__file__).resolve().parent
_PLUGINS_ROOT = _PLUGIN_DIR.parent
for extra in (str(_PLUGIN_DIR), str(_PLUGINS_ROOT)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import dyf_shared as S  # noqa: E402

logger = logging.getLogger(__name__)

VERSION = "1.0.0"
CONFIG_SCHEMA = "1.0.0"
CONFIG_PATH = _PLUGIN_DIR / "config.toml"

WRITE_TRIGGERS = ("记住", "记一下", "帮我记", "别忘了", "记录一下", "记着", "存一下")
_STOP = set("的了吗呢啊呀吧哦是在有和与就都也很把被让给对从到")
# 疑问/泛化词：这些词命中了不代表相关，检索时剔除
_GENERIC = {"我们","你们","他们","什么","是谁","哪个","多少","怎么","为什","是不",
            "不是","可以","有没","没有","告诉","一下","知道","请问","知道吗"}


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default=CONFIG_SCHEMA, description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class StoreSection(PluginConfigBase):
    __ui_label__ = "存储"

    path: str = Field(default="C:/Users/YOUR_NAME/Desktop/UESTC/Agent/记忆/记忆.jsonl", description="记忆库文件")


class AccessSection(PluginConfigBase):
    __ui_label__ = "权限"

    allow_users: list[str] = Field(
        default_factory=lambda: ["qq:1000000001"], description="允许「记住」的会话归属（白名单）"
    )


class RecallSection(PluginConfigBase):
    __ui_label__ = "检索"

    enabled: bool = Field(default=True, description="每条消息都自动检索全局记忆并注入")
    max_items: int = Field(default=4, ge=1, le=10, description="单次最多注入几条")
    min_overlap: int = Field(default=2, ge=1, le=6, description="命中所需的最小共同词数")


class MemoryConfig(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    store: StoreSection = Field(default_factory=StoreSection)
    access: AccessSection = Field(default_factory=AccessSection)
    recall: RecallSection = Field(default_factory=RecallSection)


def _bigrams(text: str) -> set[str]:
    text = re.sub(r"[\s\W_]+", "", text or "")
    return {text[i : i + 2] for i in range(len(text) - 1)} - _STOP


def _parse_when(text: str) -> str:
    """把「明天/后天/周五/11月20日」换成绝对日期，抽不出就留空。"""
    now = datetime.now()
    table = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}
    for word, delta in table.items():
        if word in text:
            return (now + timedelta(days=delta)).strftime("%Y-%m-%d")
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = now.year if month >= now.month else now.year + 1
        return f"{year:04d}-{month:02d}-{day:02d}"
    m = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    weekdays = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
    m = re.search(r"(?:周|星期)([一二三四五六日天])", text)
    if m:
        target = weekdays[m.group(1)]
        delta = (target - now.weekday()) % 7
        return (now + timedelta(days=delta or 7)).strftime("%Y-%m-%d")
    return ""


class MemoryPlugin(MaiBotPlugin):
    """全局记忆。"""

    config_model = MemoryConfig

    def __init__(self) -> None:
        super().__init__()
        self._cfg_file = S.ConfigFile(CONFIG_PATH)
        self._cfg: dict[str, Any] = {}
        self._cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        # 每个会话最近几条消息：用于「内容在上一条、'请记住'在这一条」的场景
        self._recent: dict[str, list[str]] = {}

    # ----- 生命周期 -----

    async def on_load(self) -> None:
        self._load(force=True)
        logger.info("[memory] 已加载：库=%s 条目=%d", self._cfg["store"]["path"], len(self._load_items()))

    async def on_unload(self) -> None:
        logger.info("[memory] 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        del config_data, version
        self._load(force=True)
        logger.info("[memory] 配置热更新（%s）", scope)

    def _load(self, force: bool = False) -> dict[str, Any]:
        raw = self._cfg_file.get(force)
        if not raw and self._cfg:
            return self._cfg
        st = raw.get("store") or {}
        ac = raw.get("access") or {}
        rc = raw.get("recall") or {}
        self._cfg = {
            "store": {"path": str(st.get("path") or "C:/Users/YOUR_NAME/Desktop/UESTC/Agent/记忆/记忆.jsonl")},
            "access": {"allow_users": [str(x).strip() for x in (ac.get("allow_users") or []) if str(x).strip()]},
            "recall": {
                "enabled": S.to_bool(rc.get("enabled"), True),
                "max_items": S.to_int(rc.get("max_items"), 4),
                "min_overlap": S.to_int(rc.get("min_overlap"), 2),
            },
        }
        return self._cfg

    # ----- 存取 -----

    def _path(self) -> Path:
        path = Path(self._cfg["store"]["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _load_items(self) -> list[dict[str, Any]]:
        ts, cached = self._cache
        path = self._path()
        if path.exists() and (time.time() - ts) < 5:
            return cached
        items: list[dict[str, Any]] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
        aliases = self._load_aliases()
        for item in items:
            extra = aliases.get(str(item.get("id")))
            if extra:
                item["aliases"] = extra
        self._cache = (time.time(), items)
        return items

    def _aliases_path(self) -> Path:
        return self._path().with_name("aliases.jsonl")

    def _load_aliases(self) -> dict[str, list[str]]:
        """id -> 问法变体列表。"""
        path = self._aliases_path()
        out: dict[str, list[str]] = {}
        if not path.exists():
            return out
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                out[str(item.get("id"))] = [str(x) for x in (item.get("aliases") or [])]
            except Exception:  # noqa: BLE001
                continue
        return out

    def _save_aliases(self, record_id: str, aliases: list[str]) -> None:
        if not aliases:
            return
        path = self._aliases_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": record_id, "aliases": aliases}, ensure_ascii=False) + "\n")
        self._cache = (0.0, [])

    async def _expand_aliases(self, record_id: str, text: str) -> None:
        """后台生成 3 种口语问法，用于"换种说法也能查到"。失败就算了，不影响写入。"""
        try:
            prompt = (
                "把下面这条要记住的信息，改写成 3 个不同的中文口语提问方式，供以后用不同说法查询。\n"
                "要求：每行一个，不要编号，不要解释，不要加引号，每条不超过 20 字。\n"
                f"信息：{text}"
            )
            result = await self.ctx.llm.generate(
                prompt=[{"role": "user", "content": prompt}], max_tokens=120
            )
            raw = str((result or {}).get("response") or "") if isinstance(result, dict) else ""
            aliases: list[str] = []
            for line in raw.splitlines():
                line = line.strip().strip("-•*0123456789.、 　\"「」")
                if 4 <= len(line) <= 30 and line not in aliases and line != text:
                    aliases.append(line)
            self._save_aliases(record_id, aliases[:3])
            logger.info("[memory] 生成问法变体 %d 条：%s", len(aliases[:3]), " / ".join(aliases[:3]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[memory] 生成问法变体失败：%s", exc)

    def _append(self, text: str, *, by: str, where: str) -> dict[str, Any]:
        items = self._load_items()
        record = {
            "id": f"m{len(items) + 1:04d}",
            "text": text.strip(),
            "when": _parse_when(text),
            "by": by,
            "where": where,
            "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        with self._path().open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._cache = (0.0, [])
        logger.info("[memory] 写入：%s（%s）", record["text"][:40], record["when"] or "无日期")
        return record

    def _search(self, query: str) -> list[dict[str, Any]]:
        rc = self._cfg["recall"]
        q = _bigrams(query) - _GENERIC
        if not q:
            return []
        scored: list[tuple[int, dict[str, Any]]] = []
        for item in self._load_items():
            haystack = str(item.get("text", "")) + " " + " ".join(item.get("aliases") or [])
            overlap = len(q & _bigrams(haystack))
            if item.get("when") and item["when"] in query:
                overlap += 2
            if overlap >= rc["min_overlap"]:
                scored.append((overlap, item))
        scored.sort(key=lambda x: (x[0], x[1].get("at", "")), reverse=True)
        return [item for _, item in scored[: rc["max_items"]]]

    @staticmethod
    def _extract_text(message: dict[str, Any]) -> str:
        try:
            return S.plain_text(S.unpack_message(message))
        except Exception:  # noqa: BLE001
            return ""

    # ----- Hook 1：写入 -----

    @HookHandler(
        "chat.receive.after_process",
        name="memory_write",
        description="白名单用户说「记住…」时，确定性地写入全局记忆库",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=5000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive_write(self, message: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any] | None:
        try:
            self._load()
            message = S.unpack_message(message)
            if not message:
                return None
            if isinstance(message, str):
                try:
                    import json as _json
                    message = _json.loads(message)
                except Exception:
                    return None
            if not isinstance(message, dict):
                return None
            text = self._extract_text(message)
            if not text:
                return None
            # 先记下最近消息，不管这条是不是「记住」
            cache_key = str(message.get("session_id") or message.get("message_id") or "")
            if cache_key:
                buf = self._recent.setdefault(cache_key, [])
                if not buf or buf[-1] != text:
                    buf.append(text)
                    del buf[:-5]
            if not any(word in text for word in WRITE_TRIGGERS):
                return None
            info = message.get("message_info") or {}
            platform = str(message.get("platform") or "qq")
            user_id = str((info.get("user_info") or {}).get("user_id") or "")
            group_id = str((info.get("group_info") or {}).get("group_id") or "")
            owner = S.owner_key(platform, user_id)
            if not S.is_allowed(platform, user_id, self._cfg["access"]["allow_users"]):
                logger.info("[memory] %s 不在白名单，忽略写入", owner)
                return None

            session_key = str(message.get("session_id") or message.get("message_id") or "")
            content = text
            for word in WRITE_TRIGGERS:
                content = content.replace(word, "")
            content = content.lstrip("：:，,。 ").strip()
            # 「晚上我要吃蛋包饭」+「请记住」分两条发的情况：内容回退到上一条消息
            if len(content) < 2 and session_key:
                previous = self._recent.get(session_key) or []
                if previous:
                    content = previous[-1]
                    logger.info("[memory] 内容取自上一条消息：%s", content[:30])
            if len(content) < 2:
                return None
            record = self._append(
                content, by=owner, where=f"group:{group_id}" if group_id else "private"
            )
            try:
                asyncio.create_task(self._expand_aliases(record["id"], record["text"]))
            except Exception:  # noqa: BLE001
                pass
            note = f"\n\n【已写入全局记忆】{record['text']}（{record['when'] or '无具体日期'}）"
            new_message = dict(message)
            plain = new_message.get("processed_plain_text")
            if isinstance(plain, str):
                new_message["processed_plain_text"] = plain + note
            segments = list(message.get("raw_message") or [])
            segments.append({"type": "text", "data": {"text": note}})
            new_message["raw_message"] = segments
            return {"action": "continue", "modified_kwargs": {"message": new_message}}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[memory] 写入失败：%s", exc)
            return None

    # ----- Hook 2：跨群注入 -----

    @HookHandler(
        "maisaka.planner.before_request",
        name="memory_inject",
        description="每条消息检索全局记忆，命中就注入（不区分群/私聊）",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=5000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_planner_inject(self, items: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        try:
            self._load()
            if not self._cfg["recall"]["enabled"] or not isinstance(items, list) or not items:
                return None
            question = ""
            for item in reversed(items):
                if not isinstance(item, dict):
                    continue
                for part in item.get("parts") or []:
                    if isinstance(part, dict) and part.get("type") == "text":
                        candidate = str(part.get("text") or "")
                        if candidate and "【" not in candidate[:2]:
                            question = candidate
                            break
                if question:
                    break
            if not question:
                return None
            hits = self._search(question)
            if not hits:
                return None
            body = "\n".join(
                f"- {h['text']}" + (f"（{h['when']}）" if h.get("when") else "") for h in hits
            )
            new_items = list(items)
            new_items.append(
                {
                    "item_type": "SystemMessageItem",
                    "meta": {
                        "item_id": f"mem-{int(time.time() * 1000)}",
                        "logical_turn_id": None,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    },
                    "parts": [
                        {
                            "type": "text",
                            "text": (
                                "【全局记忆·跨群共享】主人或群友之前让我记住的事，"
                                "回答时直接使用，不必再问：\n" + body
                            ),
                        }
                    ],
                }
            )
            logger.info("[memory] 注入 %d 条全局记忆（问题：%s）", len(hits), question[:24])
            new_kwargs = dict(kwargs)
            new_kwargs["items"] = new_items
            return {"action": "continue", "modified_kwargs": new_kwargs}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[memory] 注入失败：%s", exc)
            return None

    @HookHandler(
        "maisaka.replyer.before_request",
        name="memory_replyer_inject",
        description="写回复前把命中的全局记忆追加进 replyer 提示（与知识库注入同一位置，已验证稳定生效）",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=5000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_replyer_inject(self, session_id: str = "", extra_prompt: str = "", **kwargs: Any) -> dict[str, Any] | None:
        try:
            self._load()
            if not self._cfg["recall"]["enabled"]:
                return None
            # 用 after_process 缓存的最近一条用户消息当问题
            recent = self._recent.get(session_id) or []
            question = recent[-1] if recent else ""
            if not question:
                return None
            hits = self._search(question)
            if not hits:
                return None
            body = "\n".join(
                f"- {h['text']}" + (f"（{h['when']}）" if h.get("when") else "") for h in hits
            )
            extra = (
                "\n\n【全局记忆·跨群共享｜直接采用，不要再说不知道】\n"
                "下面是我以前明确记住的事（来自任何群或私聊），回答时直接用：\n" + body
            )
            out = dict(kwargs)
            out["session_id"] = session_id
            out["extra_prompt"] = (extra_prompt or "") + extra
            logger.info("[memory] replyer 注入 %d 条（问题：%s）", len(hits), question[:24])
            return {"action": "continue", "modified_kwargs": out}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[memory] replyer 注入失败：%s", exc)
            return None

    # ----- 工具 -----

    @Tool(
        "remember",
        description="把一件需要长期记住的事写进全局记忆（任何群、任何人以后都能查到）。用户说「记住…」时用。",
        brief_description="写入全局记忆",
        parameters=[
            ToolParameterInfo(name="content", param_type=ToolParamType.STRING, description="要记住的内容"),
        ],
        timeout_ms=15000,
    )
    async def tool_remember(self, content: str = "", **kwargs: Any) -> str:
        self._load()
        owner = S.owner_key(str(kwargs.get("platform") or "qq"), str(kwargs.get("user_id") or ""))
        if not S.is_allowed(str(kwargs.get("platform") or "qq"), str(kwargs.get("user_id") or ""), self._cfg["access"]["allow_users"]):
            return "只有白名单用户可以让我记住事情。"
        if not content.strip():
            return "内容为空。"
        record = self._append(content, by=owner, where="tool")
        try:
            asyncio.create_task(self._expand_aliases(record["id"], record["text"]))
        except Exception:  # noqa: BLE001
            pass
        return f"已记住：{record['text']}（{record['when'] or '无具体日期'}）"

    @Tool(
        "recall_memory",
        description="在全局记忆里搜索以前记住的事（跨群共享）。",
        brief_description="搜索全局记忆",
        parameters=[
            ToolParameterInfo(name="query", param_type=ToolParamType.STRING, description="关键词或问题"),
        ],
        timeout_ms=15000,
    )
    async def tool_recall(self, query: str = "", **kwargs: Any) -> str:
        self._load()
        hits = self._search(query)
        if not hits:
            return f"全局记忆里没有和「{query}」相关的记录。"
        return "\n".join(
            f"- {h['text']}" + (f"（{h['when']}）" if h.get("when") else "") for h in hits
        )


def create_plugin() -> MemoryPlugin:
    return MemoryPlugin()
