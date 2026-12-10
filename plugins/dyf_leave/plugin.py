# -*- coding: utf-8 -*-
"""dyf.leave —— 10 班早自习考勤登记与播报。

只用白名单（学委）能操作：
    /考勤              把今天的名单播报到目标群
    /考勤 12-09        播报指定日期（也认「昨天」「2026-12-09」）
    /考勤 查看         只在当前会话回一份，不发群
    /考勤重置          清空今天的人工登记，回到默认
    张三不在           记为缺勤
    李四请假           记为请假
    王五迟到           记为迟到
    张三在             覆盖默认值，记为到
    （一句话里可用「、」「，」空格分隔多人，也可填学号）

默认规则：除 default_absent 里的人以外，其余人都算到。
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

_PLUGIN_DIR = Path(__file__).resolve().parent
for _p in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dyf_shared as S  # noqa: E402
import leave_core as C  # noqa: E402

logger = logging.getLogger(__name__)

VERSION = "1.0.0"
CONFIG_SCHEMA = "1.0.0"
CONFIG_PATH = _PLUGIN_DIR / "config.toml"

_DEFAULT_STORE = "C:/Users/Dr_DYF/Desktop/UESTC/Agent/考勤/考勤.jsonl"
_DEFAULT_MEMBERS = "C:/Users/Dr_DYF/Desktop/UESTC/Agent/考勤/成员映射.json"
_DEFAULT_ABSENT: list[str] = []
_DEFAULT_GROUP = "1105779714"

# 开头的 @机器人 要去掉，否则「@麦麦 张三不在」认不出来
_RE_AT = re.compile(r"^(?:<qqbot-at-user[^>]*/>|@\S+\s*)+")

# 第一人称：靠通讯录映射到真名。故意不收单字「在」，避免「我在」这种日常闲聊被登记
_RE_SELF = re.compile(
    r"^(?:我|本人|咱)\s*"
    r"(?:今天|今早|今儿|明天|明早|明儿|后天|已经|要|打算|想|准备)*\s*"
    r"(不在|没来|没到|请假了|请个假|请了假|请假|迟到|晚到|到了|来了)"
    r"\s*[。.!！~～呀啊哦了呢吧]*$"
)


def _strip_at(text: str) -> str:
    return _RE_AT.sub("", text or "").strip()


def _log(text: str) -> None:
    logger.info("[leave] %s", text)


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default=CONFIG_SCHEMA, description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class StoreSection(PluginConfigBase):
    __ui_label__ = "存储"

    path: str = Field(default=_DEFAULT_STORE, description="考勤记录文件（jsonl，只追加）")


class AccessSection(PluginConfigBase):
    __ui_label__ = "权限"

    allow_users: list[str] = Field(
        default_factory=lambda: ["qq:3428853925"],
        description="有权登记和播报的会话归属（学委白名单）",
    )


class RulesSection(PluginConfigBase):
    __ui_label__ = "规则"

    default_absent: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_ABSENT),
        description="默认记为缺勤的人，其余人默认记为到",
    )


class TargetSection(PluginConfigBase):
    __ui_label__ = "播报"

    group_id: str = Field(default=_DEFAULT_GROUP, description="/考勤 发送的目标群号；留空则只回到当前会话")
    title: str = Field(default="10班早自习", description="播报文本开头")
    ack: bool = Field(default=True, description="登记后是否在当前会话回一句确认")


class SilenceSection(PluginConfigBase):
    __ui_label__ = "静默"

    groups: list[str] = Field(
        default_factory=lambda: ["692922381"],
        description="这些群里只处理考勤，其余消息一概不接话",
    )


class LeaveConfig(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    store: StoreSection = Field(default_factory=StoreSection)
    access: AccessSection = Field(default_factory=AccessSection)
    rules: RulesSection = Field(default_factory=RulesSection)
    target: TargetSection = Field(default_factory=TargetSection)
    silence: SilenceSection = Field(default_factory=SilenceSection)


class LeavePlugin(MaiBotPlugin):
    """早自习考勤。"""

    config_model = LeaveConfig

    def __init__(self) -> None:
        super().__init__()
        self._cfg_file = S.ConfigFile(CONFIG_PATH)
        self._cfg: dict[str, Any] = {}

    # ----- 生命周期 -----

    async def on_load(self) -> None:
        self._load(force=True)
        _log(
            "已加载：名单 %d 人；默认缺勤 %s；目标群 %s；存储 %s"
            % (
                len(C.NAMES),
                "、".join(self._cfg["rules"]["default_absent"]) or "无",
                self._cfg["target"]["group_id"] or "（只回会话）",
                self._cfg["store"]["path"],
            )
        )

    async def on_unload(self) -> None:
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
        ru = raw.get("rules") or {}
        tg = raw.get("target") or {}
        si = raw.get("silence") or {}
        self._cfg = {
            "store": {"path": str(st.get("path") or _DEFAULT_STORE)},
            "access": {
                "allow_users": [str(x).strip() for x in (ac.get("allow_users") or []) if str(x).strip()]
            },
            "rules": {
                "default_absent": [
                    str(x).strip() for x in (ru.get("default_absent") or []) if str(x).strip()
                ]
            },
            "target": {
                "group_id": re.sub(r"\D", "", str(tg.get("group_id") or "")),
                "title": str(tg.get("title") or "10班早自习"),
                "ack": S.to_bool(tg.get("ack"), True),
                "at_user": re.sub(r"\D", "", str(tg.get("at_user") or "")),
            },
            "members": {
                "path": str((raw.get("members") or {}).get("path") or _DEFAULT_MEMBERS)
            },
            "silence": {
                "groups": [
                    re.sub(r"\D", "", str(x)) for x in (si.get("groups") or []) if str(x).strip()
                ]
            },
        }
        return self._cfg

    # ----- 存取 -----

    def _path(self) -> Path:
        p = Path(self._cfg["store"]["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _append(self, rec: dict[str, Any]) -> None:
        rec = dict(rec)
        rec.setdefault("ts", time.time())
        rec.setdefault("at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        with self._path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _records(self) -> list[dict[str, Any]]:
        p = self._path()
        if not p.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out

    def _rows(self, day: date) -> dict[str, str]:
        return C.status_map(self._records(), day, self._cfg["rules"]["default_absent"])

    def _qq_names(self) -> dict[str, str]:
        """QQ号 -> 真名，来自 MaiBot 通讯录（person_info）导出的映射文件。"""
        try:
            data = json.loads(Path(self._cfg["members"]["path"]).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}

    def _parse_self(
        self, text: str, platform: str, user_id: str
    ) -> list[tuple[str, str]] | None:
        """「我请假」这类第一人称：查通讯录换成真名再登记。"""
        m = _RE_SELF.match((text or "").strip())
        if not m:
            return None
        name = self._qq_names().get(str(user_id))
        if not name:
            _log("通讯录里查不到 %s:%s 的真名，本次不自动登记" % (platform, user_id))
            return None
        return [(name, C.VERB_STATUS[m.group(1)])]

    @staticmethod
    def _fmt_marks(marks: list[tuple[str, str]]) -> str:
        """把 [(名字, 状态)] 归组成「请假 甲、乙；迟到 丙」。"""
        groups: dict[str, list[str]] = {}
        order: list[str] = []
        for name, status in marks:
            if status not in groups:
                groups[status] = []
                order.append(status)
            groups[status].append(name)
        return "；".join(
            "%s %s" % (C.STATUS_LABEL.get(st, st), "、".join(groups[st])) for st in order
        )

    async def _handle_self_leave(
        self, text: str, platform: str, user_id: str, stream: str
    ) -> dict[str, Any] | None:
        """同学自助请假：只记本人，话里带「请」或「假」就算。"""
        if not C.is_self_leave(text):
            return None
        name = self._qq_names().get(str(user_id))
        if not name:
            return None  # 名单外的人（家长、外班）不记账也不回话

        # 话里点到别的同学，多半是想替别人报，自助通道不接
        others = [n for n in C.NAMES if n != name and n in text]
        if not others:
            others = [nm for sid, nm in C.ROSTER if nm != name and sid in text]
        if others:
            await self._ack(stream, "只能给自己请假；替 %s 记请找学委。" % "、".join(others))
            return {"action": "abort", "custom_result": {"reason": "dyf.leave 非本人"}}

        day = C.day_hint(text)
        owner = S.owner_key(platform, user_id)
        self._append(
            {
                "date": day.isoformat(),
                "who": name,
                "status": C.LEAVE,
                "by": owner,
                "raw": text,
                "self": True,
            }
        )
        _log("SELF-LEAVE %s %s by %s raw=%s" % (name, day.isoformat(), owner, text))
        if self._cfg["target"]["ack"]:
            await self._ack(stream, "%d月%d日 记好了：请假 %s" % (day.month, day.day, name))
        return {"action": "abort", "custom_result": {"reason": "dyf.leave 同学请假"}}

    def _silence_abort(self, group_id: str) -> dict[str, Any] | None:
        """静默群：考勤以外一律不接话，直接中止本轮。"""
        if group_id and group_id in self._cfg["silence"]["groups"]:
            return {"action": "abort", "custom_result": {"reason": "dyf.leave 静默群"}}
        return None

    # ----- 入口 -----

    @HookHandler(
        "chat.receive.after_process",
        name="leave_dispatch",
        description="识别「张三不在」「/考勤」等考勤语句并处理，处理后中止本轮正常回复",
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
            if not text:
                return None

            info = raw.get("message_info") or {}
            if not isinstance(info, dict):
                info = {}
            user_id = str((info.get("user_info") or {}).get("user_id") or "")
            platform = str(raw.get("platform") or "qq")
            stream = str(raw.get("session_id") or "")
            ginfo = info.get("group_info") or {}
            group_id = ""
            if isinstance(ginfo, dict):
                group_id = re.sub(r"\D", "", str(ginfo.get("group_id") or ""))
            if not user_id or not stream:
                return None
            if not S.is_allowed(platform, user_id, self._cfg["access"]["allow_users"]):
                res = await self._handle_self_leave(text, platform, user_id, stream)
                if res:
                    return res
                return self._silence_abort(group_id)

            # 1) 斜杠命令
            m = C.RE_CMD.match(text)
            if m:
                reply = await self._handle_cmd((m.group("arg") or "").strip(), platform, user_id)
                await self._ack(stream, reply)
                return {"action": "abort", "custom_result": {"reason": "dyf.leave 考勤命令"}}

            # 2) 张三不在 / 李四请假
            marks = C.parse_mark(text)
            if not marks:
                marks = self._parse_self(text, platform, user_id)
            if not marks:
                return self._silence_abort(group_id)
            day = C.day_hint(text)
            owner = S.owner_key(platform, user_id)
            for name, status in marks:
                self._append(
                    {"date": day.isoformat(), "who": name, "status": status, "by": owner, "raw": text}
                )
            _log("MARK %s by %s raw=%s" % (self._fmt_marks(marks), owner, text))
            if self._cfg["target"]["ack"]:
                await self._ack(
                    stream, "%d月%d日 记好了：%s" % (day.month, day.day, self._fmt_marks(marks))
                )
            return {"action": "abort", "custom_result": {"reason": "dyf.leave 已登记"}}
        except Exception as exc:  # noqa: BLE001
            _log("ERROR hook: %s: %s" % (type(exc).__name__, exc))
            return None

    # ----- 命令 -----

    async def _handle_cmd(self, arg: str, platform: str, user_id: str) -> str:
        today = date.today()
        owner = S.owner_key(platform, user_id)
        tokens = [x for x in re.split(r"\s+", (arg or "").strip()) if x]

        if any(x in ("重置", "清零", "reset") for x in tokens):
            self._append({"date": today.isoformat(), "action": "reset", "by": owner})
            _log("RESET %s by %s" % (today.isoformat(), owner))
            return "已清空 %d月%d日 的人工登记，回到默认值（除默认缺勤外都算到）。" % (today.month, today.day)

        only_view = any(x in ("查看", "看", "预览") for x in tokens)
        rest = " ".join(x for x in tokens if x not in ("查看", "看", "预览"))
        day = today if not rest else C.parse_day(rest, today)
        if day is None:
            return "日期没看懂。用法：/考勤、/考勤 12-09、/考勤 查看、/考勤重置"

        rows = self._rows(day)
        body = C.summarize(rows, self._cfg["target"]["title"])
        stamp = "%d月%d日" % (day.month, day.day)
        gid = self._cfg["target"]["group_id"]

        if only_view or not gid:
            extra = C.detail_lines(rows)
            return "%s：%s%s" % (stamp, body, ("\n" + "\n".join(extra)) if extra else "")

        ok, err = await self._send_group(body)
        _log("SEND group=%s day=%s ok=%s %s" % (gid, day.isoformat(), ok, err))
        if ok:
            return "已发到群 %s：%s" % (gid, body)
        return "发到群 %s 失败：%s\n%s：%s" % (gid, err, stamp, body)

    async def _send_group(self, text: str) -> tuple[bool, str]:
        gid = self._cfg["target"]["group_id"]
        if not gid:
            return False, "未配置目标群"
        sid = await S.resolve_stream_id(self.ctx, group_id=gid, platform="qq")
        if not sid:
            return False, "找不到群 %s 的会话（机器人可能不在该群）" % gid

        at_user = self._cfg["target"]["at_user"]
        if at_user:
            ok, err = await self._send_group_at(text, sid, at_user)
            if ok:
                return True, ""
            _log("带 @ 发送失败（%s），退回纯文本" % err)

        try:
            ok = await self.ctx.send.text(text, sid)
        except Exception as exc:  # noqa: BLE001
            return False, "%s: %s" % (type(exc).__name__, exc)
        return bool(ok), "" if ok else "send.text 返回失败"

    async def _send_group_at(self, text: str, sid: str, at_user: str) -> tuple[bool, str]:
        """@ 负责人 + 正文。段格式按 SnowLuma 适配器的要求：
        at 段 data 是 dict（target_user_id），text 段 data 必须是裸字符串 ——
        写成 {"text": ...} 会被 encoder 的 str(item["data"]) 拼成 dict 字面量发出去。
        """
        segments = [
            {"type": "at", "data": {"target_user_id": str(at_user)}},
            {"type": "text", "data": " " + text},
        ]
        try:
            res = await self.ctx.call_capability(
                "send.hybrid",
                stream_id=sid,
                segments=segments,
                processed_plain_text=text,
            )
        except Exception as exc:  # noqa: BLE001
            return False, "%s: %s" % (type(exc).__name__, exc)
        if isinstance(res, dict):
            ok = bool(res.get("sent", res.get("success", True)))
            if ok:
                return True, ""
            return False, str(res.get("error") or res.get("message") or "能力返回失败")
        if res is False or res is None:
            return False, "能力返回 %r" % (res,)
        return True, ""

    async def _ack(self, stream_id: str, text: str) -> None:
        if not text or not stream_id:
            return
        try:
            await self.ctx.send.text(text, stream_id)
        except Exception as exc:  # noqa: BLE001
            _log("ack 失败：%s" % exc)


def create_plugin() -> MaiBotPlugin:
    return LeavePlugin()
