# -*- coding: utf-8 -*-
"""dyf.answer —— 科目答案库。

主人用命令录入，同学用自然语言问，模型调工具取。

    /存答案 12-10 线性代数 第三章习题 | 1.A 2.B 3.C
    /存答案私 12-10 线性代数 教师版 | ...        （只主人可见）
    /答案列表                                      （主人）
    /答案 线性代数                                 （主人直接查）
    /答案删 12-10 线性代数                         （主人）

同学问「有没有线性代数答案」时，模型调用 answer_lookup 工具，只返回 public 的。
答案按 md 存盘，过期（默认 7 天）自动清理。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import (
    ErrorPolicy,
    HookMode,
    HookOrder,
    ToolParamType,
    ToolParameterInfo,
)

_PLUGIN_DIR = Path(__file__).resolve().parent
for _p in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dyf_shared as S  # noqa: E402
import answer_core as C  # noqa: E402

logger = logging.getLogger(__name__)

VERSION = "1.0.0"
CONFIG_SCHEMA = "1.0.0"
CONFIG_PATH = _PLUGIN_DIR / "config.toml"

_DEFAULT_STORE = "C:/Users/Dr_DYF/Desktop/UESTC/Agent/答案"
_RE_AT = re.compile(r"^(?:<qqbot-at-user[^>]*/>|@\S+\s*)+")


def _strip_at(text: str) -> str:
    return _RE_AT.sub("", text or "").strip()


def _log(text: str) -> None:
    logger.info("[answer] %s", text)


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default=CONFIG_SCHEMA, description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class StoreSection(PluginConfigBase):
    __ui_label__ = "存储"

    dir: str = Field(default=_DEFAULT_STORE, description="答案库根目录")
    retention_days: int = Field(default=7, description="保留天数，超期自动清理")
    prune_at: str = Field(default="03:00", description="每天几点清理，HH:MM")
    author: str = Field(default="By DYF-Bot", description="md 里的作者行")


class AccessSection(PluginConfigBase):
    __ui_label__ = "权限"

    allow_users: list[str] = Field(
        default_factory=lambda: ["qq:1000000001"],
        description="能录入和删除的账号（主人）",
    )


class AnswerConfig(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    store: StoreSection = Field(default_factory=StoreSection)
    access: AccessSection = Field(default_factory=AccessSection)


class AnswerPlugin(MaiBotPlugin):
    """科目答案库。"""

    config_model = AnswerConfig

    def __init__(self) -> None:
        super().__init__()
        self._cfg_file = S.ConfigFile(CONFIG_PATH)
        self._cfg: dict[str, Any] = {}
        self._task: asyncio.Task | None = None

    # ----- 生命周期 -----

    async def on_load(self) -> None:
        self._load(force=True)
        path = self._root()
        _log("已加载：库=%s 记录=%d 保留=%d 天" % (path, len(self._load_index()), self._cfg["store"]["retention_days"]))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def on_unload(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        _log("已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        del config_data, version
        self._load(force=True)
        _log("配置热更新（%s）" % scope)

    def _load(self, force: bool = False) -> dict[str, Any]:
        raw = self._cfg_file.get(force)
        if not raw and self._cfg:
            return self._cfg
        st = raw.get("store") or {}
        ac = raw.get("access") or {}
        self._cfg = {
            "store": {
                "dir": str(st.get("dir") or _DEFAULT_STORE),
                "retention_days": max(1, S.to_int(st.get("retention_days"), 7)),
                "prune_at": str(st.get("prune_at") or "03:00"),
                "author": str(st.get("author") or "By DYF-Bot"),
            },
            "access": {
                "allow_users": [
                    str(x).strip() for x in (ac.get("allow_users") or []) if str(x).strip()
                ]
            },
        }
        return self._cfg

    # ----- 存取 -----

    def _root(self) -> Path:
        root = Path(self._cfg["store"]["dir"])
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _index_path(self) -> Path:
        return self._root() / "索引.json"

    def _load_index(self) -> list[dict[str, Any]]:
        path = self._index_path()
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return []
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    def _save_index(self, rows: list[dict[str, Any]]) -> None:
        self._index_path().write_text(
            json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8"
        )

    def _allowed(self, platform: str, user_id: str) -> bool:
        return S.is_allowed(platform, user_id, self._cfg["access"]["allow_users"])

    # ----- 入口：命令 -----

    @HookHandler(
        "chat.receive.after_process",
        name="answer_commands",
        description="处理 /存答案 与 /答案 系列命令",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=20000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive(self, message: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        try:
            self._load()
            raw = S.unpack_message(message)
            if not raw:
                return None
            text = _strip_at(S.plain_text(raw).strip())
            if not text or not text.startswith(("/存答案", "/答案", "／存答案", "／答案")):
                return None

            info = raw.get("message_info") or {}
            if not isinstance(info, dict):
                info = {}
            user_id = str((info.get("user_info") or {}).get("user_id") or "")
            platform = str(raw.get("platform") or "qq")
            stream = str(raw.get("session_id") or "")
            if not user_id or not stream:
                return None
            if not self._allowed(platform, user_id):
                return None  # 不是主人就交给普通对话，别暴露这套命令

            owner = S.owner_key(platform, user_id)
            reply = await self._dispatch(text, owner)
            if reply:
                await self._ack(stream, reply)
            return {"action": "abort", "custom_result": {"reason": "dyf.answer"}}
        except Exception as exc:  # noqa: BLE001
            _log("ERROR hook: %s: %s" % (type(exc).__name__, exc))
            return None

    async def _dispatch(self, text: str, owner: str) -> str:
        if C.RE_SAVE.match(text):
            return self._do_save(text, owner)

        m = C.RE_QUERY.match(text)
        if not m:
            return ""
        sub = (m.group("sub") or "").strip()
        rest = (m.group("rest") or "").strip()

        if sub in ("列表", "清空"):
            if sub == "清空":
                return "这个太危险，先不做。要删就用 /答案删 <日期> <科目>。"
            return self._fmt_list()
        if sub == "删":
            return self._do_delete(rest)
        if sub == "改名":
            return self._do_rename(rest)
        # /答案 科目 或 /答案查询 科目
        return self._do_query(rest)

    def _auto_title(self, subject: str, day: date) -> str:
        """标题洗不出来时用「科目#序号」，同一天同科目第几份。"""
        records = self._load_index()
        same = [
            r
            for r in records
            if str(r.get("date")) == day.isoformat() and str(r.get("subject")) == subject
        ]
        return "%s#%d" % (subject, len(same) + 1)

    def _do_rename(self, rest: str) -> str:
        if "|" not in rest:
            return "用法：/答案改名 12-10 英语 | 新标题"
        head, raw_title = rest.split("|", 1)
        new_title = C.clean_title(raw_title)
        if not new_title:
            return "新标题是空的。"

        tokens = [x for x in re.split(r"\s+", head.strip()) if x]
        day = C.parse_day(tokens[0]) if tokens else None
        subject = tokens[1] if len(tokens) > 1 else ""
        records = self._load_index()
        hits = C.match_records(records, subject=subject, day=day, include_private=True)
        if not hits:
            return "没找到匹配的记录。"
        if len(hits) > 1:
            return "匹配到 %d 条，请把日期和科目写全：%s" % (
                len(hits),
                "、".join(str(r.get("title")) for r in hits),
            )

        rec = hits[0]
        old_rel = str(rec.get("path") or "")
        old_path = self._root() / old_rel
        rec["title"] = new_title
        rec["path"] = "%s/%s" % (rec.get("visibility") or C.VIS_PUBLIC, C.safe_filename(rec))
        new_path = self._root() / str(rec["path"])
        new_path.parent.mkdir(parents=True, exist_ok=True)
        new_path.write_text(C.build_markdown(rec, self._cfg["store"]["author"]), encoding="utf-8")
        if old_rel and str(old_path) != str(new_path):
            try:
                old_path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                _log("删旧文件失败 %s：%s" % (old_rel, exc))
        self._save_index(
            [rec if str(r.get("id")) == str(rec.get("id")) else r for r in records]
        )
        _log("RENAME %s -> %s" % (old_rel, rec["path"]))
        return "标题已改成「%s」\n文件：%s" % (new_title, rec["path"])

    # ----- 录入 -----

    def _do_save(self, text: str, owner: str) -> str:
        parsed = C.parse_save(text)
        if not parsed:
            return (
                "没认出日期和科目。用法：\n"
                "/存答案 12-10 线性代数 第三章习题 | 1.A 2.B 3.C\n"
                "也可以直接换行：第一行写「日期 科目 标题」，下面全是正文。\n"
                "开头带「1. 张翼」这类前缀没关系，会自动跳过；不写日期就按今天算。"
            )

        if not parsed.get("title"):
            parsed["title"] = self._auto_title(parsed["subject"], parsed["day"])
            parsed["id"] = C.make_id(
                parsed["day"], parsed["subject"], parsed["title"], parsed["body"]
            )

        records = self._load_index()
        rec = {
            "id": parsed["id"],
            "date": parsed["day"].isoformat(),
            "subject": parsed["subject"],
            "title": parsed["title"],
            "visibility": parsed["visibility"],
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "by": owner,
            "body": parsed["body"],
        }
        rel = "%s/%s" % (rec["visibility"], C.safe_filename(rec))
        rec["path"] = rel

        target = self._root() / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(C.build_markdown(rec, self._cfg["store"]["author"]), encoding="utf-8")

        records = [r for r in records if str(r.get("id")) != rec["id"]]
        records.append(rec)
        self._save_index(records)

        _log(
            "SAVE id=%s date=%s subject=%s vis=%s chars=%d by %s"
            % (rec["id"], rec["date"], rec["subject"], rec["visibility"], len(rec["body"]), owner)
        )
        return "已存好「%s」（%s %s，%s）。\n文件：%s" % (
            rec["title"],
            rec["date"],
            rec["subject"],
            "仅你可看" if rec["visibility"] == C.VIS_PRIVATE else "同学可查",
            rel,
        )

    # ----- 查询与删除 -----

    def _fmt_list(self) -> str:
        records = self._load_index()
        if not records:
            return "答案库是空的。"
        lines = ["📚 答案库（%d 条）" % len(records), ""]
        for rec in sorted(records, key=lambda r: str(r.get("date") or ""), reverse=True):
            tag = "私" if str(rec.get("visibility")) == C.VIS_PRIVATE else "公"
            lines.append(
                "[%s] %s %s %s  %s"
                % (tag, rec.get("date"), rec.get("subject"), rec.get("title"), rec.get("id"))
            )
        return "\n".join(lines)

    def _do_delete(self, rest: str) -> str:
        if not rest:
            return "要删哪条？用法：/答案删 12-10 线性代数"
        tokens = [x for x in re.split(r"\s+", rest) if x]
        day = C.parse_day(tokens[0]) if tokens else None
        subject = tokens[1] if len(tokens) > 1 else ""
        if day is None and not subject:
            return "没看懂。用法：/答案删 12-10 线性代数"

        records = self._load_index()
        hits = C.match_records(
            records, subject=subject, day=day, include_private=True
        )
        if not hits:
            return "没找到匹配的记录。"

        ids = {str(r.get("id")) for r in hits}
        removed = []
        for rec in records:
            if str(rec.get("id")) in ids:
                try:
                    (self._root() / str(rec.get("path"))).unlink(missing_ok=True)
                except Exception as exc:  # noqa: BLE001
                    _log("删文件失败 %s：%s" % (rec.get("path"), exc))
                removed.append(rec)
        self._save_index([r for r in records if str(r.get("id")) not in ids])
        _log("DELETE %d 条：%s" % (len(removed), ids))
        return "删掉 %d 条：%s" % (
            len(removed),
            "、".join(str(r.get("title")) for r in removed),
        )

    def _do_query(self, rest: str) -> str:
        if not rest:
            return "要查哪科？用法：/答案 线性代数 或 /答案 12-10 线性代数"
        tokens = [x for x in re.split(r"\s+", rest) if x]
        day = None
        subject = rest
        if tokens and C.parse_day(tokens[0]) is not None and len(tokens) > 1:
            day = C.parse_day(tokens[0])
            subject = " ".join(tokens[1:])
        hits = C.match_records(
            self._load_index(), subject=subject, day=day, include_private=True
        )
        if not hits:
            return "没有找到「%s」的答案。" % subject
        lines = ["命中 %d 条：" % len(hits), ""]
        for rec in hits:
            tag = "私" if str(rec.get("visibility")) == C.VIS_PRIVATE else "公"
            lines.append("[%s] %s %s  %s" % (tag, rec.get("date"), rec.get("title"), rec.get("path")))
        lines.append("")
        lines.append("（同学问时会自动发对应文件）")
        return "\n".join(lines)

    # ----- 工具：给模型用 -----

    @Tool(
        "answer_lookup",
        description=(
            "查班里存的科目答案。同学问「有没有线性代数答案」「昨天高数答案发我」时调用。"
            "subject 填科目（线代/高数/线性代数都行），date 填日期如 12-10，不确定就不填。"
            "命中会自动把答案文件发给提问的人；没命中就如实说没有，并反问是哪天哪科。"
        ),
        brief_description="查科目答案",
        parameters=[
            ToolParameterInfo(name="subject", param_type=ToolParamType.STRING, description="科目名，如 线性代数、高数"),
            ToolParameterInfo(name="date", param_type=ToolParamType.STRING, description="日期，如 12-10；不确定留空"),
        ],
        timeout_ms=60000,
    )
    async def tool_answer_lookup(
        self, subject: str = "", date: str = "", **kwargs: Any
    ) -> str:
        self._load()
        platform = str(kwargs.get("platform") or "qq")
        user_id = str(kwargs.get("user_id") or "")
        group_id = str(kwargs.get("group_id") or "")
        stream_id = str(kwargs.get("stream_id") or "")

        is_owner = bool(user_id) and self._allowed(platform, user_id)
        day = C.parse_day(date) if str(date or "").strip() else None
        hits = C.match_records(
            self._load_index(),
            subject=subject,
            day=day,
            include_private=is_owner,
        )
        _log(
            "LOOKUP subject=%r date=%r by=%s owner=%s hits=%d"
            % (subject, date, S.owner_key(platform, user_id), is_owner, len(hits))
        )
        if not hits:
            return "答案库里没有「%s」%s的记录。可以问对方是哪天、哪一科。" % (
                subject or "这个科目",
                ("（%s）" % day.isoformat()) if day else "",
            )

        limit = 3
        picked = hits[:limit]
        lines: list[str] = []
        for index, rec in enumerate(picked, 1):
            path = self._root() / str(rec.get("path") or "")
            head = "%d. %s（%s %s）" % (
                index,
                rec.get("title") or "未命名",
                rec.get("date"),
                rec.get("subject"),
            )
            if not path.is_file():
                lines.append(head + " 文件丢了")
                continue
            try:
                await S.deliver(
                    self.ctx,
                    path,
                    "text/markdown",
                    stream_id=stream_id,
                    user_id="" if group_id else user_id,
                    group_id=group_id,
                    platform=platform,
                )
                lines.append(head + " 已发")
            except Exception as exc:  # noqa: BLE001
                lines.append(head + " 发送失败：%s" % exc)

        extra = ""
        if len(hits) > limit:
            extra = "\n另有 %d 条超过单次 %d 条上限，没发：%s" % (
                len(hits) - limit,
                limit,
                "、".join(str(r.get("title")) for r in hits[limit:]),
            )
        return "找到 %d 条：\n%s%s" % (len(hits), "\n".join(lines), extra)

    # ----- 清理 -----

    def _prune(self) -> str:
        records = self._load_index()
        days = self._cfg["store"]["retention_days"]
        keep, drop = C.prune(records, datetime.now(), days)
        if not drop:
            return "没有过期记录"
        for rec in drop:
            try:
                (self._root() / str(rec.get("path"))).unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                _log("删文件失败 %s：%s" % (rec.get("path"), exc))
        self._save_index(keep)
        _log("PRUNE 删除 %d 条（保留 %d 天）" % (len(drop), days))
        return "删除 %d 条" % len(drop)

    def _next_prune(self) -> datetime:
        raw = str(self._cfg["store"]["prune_at"] or "03:00")
        try:
            hour, minute = (int(x) for x in raw.split(":"))
        except Exception:  # noqa: BLE001
            hour, minute = 3, 0
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    async def _loop(self) -> None:
        while True:
            try:
                target = self._next_prune()
                wait = max(60.0, (target - datetime.now()).total_seconds())
                _log("下次清理：%s" % target.strftime("%m-%d %H:%M"))
                await asyncio.sleep(wait)
                self._prune()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log("清理循环出错：%s" % exc)
                await asyncio.sleep(600)

    async def _ack(self, stream_id: str, text: str) -> None:
        if not text or not stream_id:
            return
        try:
            await self.ctx.send.text(text, stream_id)
        except Exception as exc:  # noqa: BLE001
            _log("ack 失败：%s" % exc)


def create_plugin() -> MaiBotPlugin:
    return AnswerPlugin()
