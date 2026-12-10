from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

# 名单不写进代码：真实姓名和学号属于个人信息，源码要能公开。
# 放在独立 JSON 里，可用环境变量 DYF_LEAVE_ROSTER 指定；缺失时用示例三人兜底。
_ROSTER_PATH = Path(
    os.environ.get("DYF_LEAVE_ROSTER")
    or "C:/Users/Dr_DYF/Desktop/UESTC/Agent/考勤/名单.json"
)
_FALLBACK_ROSTER: tuple[tuple[str, str], ...] = (
    ("2026000000001", "示例甲"),
    ("2026000000002", "示例乙"),
    ("2026000000003", "示例丙"),
)


def _read_roster(path: Path) -> tuple[tuple[str, str], ...]:
    """读 [{sid,name}, ...] 或 {sid: name}；读不到就用兜底名单，避免插件起不来。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return _FALLBACK_ROSTER
    items: list[tuple[str, str]] = []
    if isinstance(data, dict):
        items = [(str(k), str(v)) for k, v in data.items()]
    elif isinstance(data, list):
        for it in data:
            if isinstance(it, dict):
                sid = str(it.get("sid") or it.get("id") or "")
                nm = str(it.get("name") or "")
            elif isinstance(it, (list, tuple)) and len(it) == 2:
                sid, nm = str(it[0]), str(it[1])
            else:
                continue
            if sid and nm:
                items.append((sid, nm))
    return tuple(items) or _FALLBACK_ROSTER


ROSTER: tuple[tuple[str, str], ...] = _read_roster(_ROSTER_PATH)

ID_TO_NAME = {sid: name for sid, name in ROSTER}
NAME_TO_ID = {name: sid for sid, name in ROSTER}
NAMES = tuple(name for _, name in ROSTER)

PRESENT, LEAVE, LATE, ABSENT = "present", "leave", "late", "absent"
STATUS_LABEL = {PRESENT: "到", LEAVE: "请假", LATE: "迟到", ABSENT: "缺勤"}

# 动词 -> 状态。长的放前面，避免「请假了」被「请假」截断。
VERB_STATUS = {
    "请假了": LEAVE,
    "请个假": LEAVE,
    "请了假": LEAVE,
    "不在": ABSENT,
    "没来": ABSENT,
    "没到": ABSENT,
    "缺席": ABSENT,
    "请假": LEAVE,
    "迟到": LATE,
    "晚到": LATE,
    "到了": PRESENT,
    "来了": PRESENT,
    "在": PRESENT,
}

# 一个「人」的写法：中文/英文姓名，或 8~14 位学号
_ITEM = r"(?:[A-Za-z\u4e00-\u9fa5·]{2,10}|\d{8,14})"
_SEP = r"[、,，\s]+"
_VERB_ALT = "|".join(sorted(VERB_STATUS, key=len, reverse=True))
_TAIL = r"[。.!！~～呀啊哦了呢吧]*"

# 动词必须落在消息末尾；人名部分另行整条校验，避免「张三在不在」被当成登记
RE_VERB_END = re.compile(rf"(?P<verb>{_VERB_ALT})\s*{_TAIL}$")
RE_WHO = re.compile(rf"^{_ITEM}(?:{_SEP}{_ITEM})*$")

# --- 分段识别：一句里可以有「各自状态」的人，也允许后面跟解释 ---
# 名字的所有写法：姓名与学号，最长优先，保证不会被更短的名字抢先切走
_NAME_ALT = "|".join(
    re.escape(x) for x in sorted(
        list(NAMES) + [sid for sid, _ in ROSTER], key=len, reverse=True
    )
)
_NAME_RE = re.compile(_NAME_ALT)
# 名字之间、名字与动词之间的连接词与虚词（「A和B请假」「A、B都请假」「A今天请假」）
_CONJ = (
    r"(?:还有|都也|也都|明天|明早|明儿|后天|今天|今早|今儿|早上|上午|下午|已经"
    r"|和|跟|与|及|都|也|已|还|[、,，;；\s])"
)
_LEAD_SEP = re.compile(r"^[、,，;；\s]+")

# 一段「名字族 + 动词 + 语气尾巴」
RE_ONE = re.compile(
    rf"(?P<names>(?:(?:{_NAME_ALT}){_CONJ}*)+)"
    rf"(?P<verb>{_VERB_ALT})"
    rf"{_TAIL}"
)

RE_CMD = re.compile(r"^[/／]考勤\s*(?P<arg>.*)$", re.S)


def parse_day(arg: str, today: date | None = None) -> date | None:
    """把「」「今天」「昨天」「12-09」「2026-12-09」解析成日期；认不出返回 None。"""
    today = today or date.today()
    a = (arg or "").strip()
    if not a or a in ("今天", "今日", "今天的"):
        return today
    if a in ("昨天", "昨日", "昨天的"):
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})日?", a)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[-./月](\d{1,2})日?", a)
    if m:
        try:
            return date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


_DAY_HINTS = (
    ("后天", 2),
    ("明天", 1),
    ("明早", 1),
    ("明儿", 1),
    ("今日", 0),
    ("今天", 0),
    ("今早", 0),
    ("今儿", 0),
)
RE_DAY_HINT = re.compile("|".join(k for k, _ in _DAY_HINTS))
_HINT_OFFSET = dict(_DAY_HINTS)


def day_hint(text: str, today: date | None = None) -> date:
    """从话里认「明天」「后天」这类日期词，没有就按今天。

    「今天请明天的假」要登记到明天，所以登记日期跟着话里的日子走。
    """
    today = today or date.today()
    m = RE_DAY_HINT.search(text or "")
    if not m:
        return today
    return today + timedelta(days=_HINT_OFFSET[m.group(0)])


# 同学自助请假：句子里出现「请」或「假」就算，下面这些是别处的用法
RE_NOT_LEAVE = re.compile(
    r"请问|请教|请客|请勿|请帮|请发|请看|请进|请坐|请转|假的|假话|假如|假设|假名|假发|假期"
)


def is_self_leave(text: str) -> bool:
    """同学说的一句算不算请假：「请」和「假」必须同时出现，常见误词除外。"""
    t = (text or "").strip()
    if not t:
        return False
    if "请" not in t or "假" not in t:
        return False
    return RE_NOT_LEAVE.search(t) is None


def match_names(blob: str) -> list[str]:
    """从一段文字里认出名单上的人（只认全等：姓名或学号）。"""
    out: list[str] = []
    for tok in re.split(r"[、,，\s]+", blob or ""):
        tok = tok.strip()
        if not tok:
            continue
        if tok in ID_TO_NAME:
            out.append(ID_TO_NAME[tok])
        elif tok in NAME_TO_ID:
            out.append(tok)
    return list(dict.fromkeys(out))


def match_members(members: Iterable[dict]) -> dict[str, str]:
    """从群成员列表里认出本班的人，返回 {QQ号: 真名}。

    群名片格式五花八门（「甘肃 张三」「2026000000007李四」「新疆王五」），
    所以姓名全等、姓名去「·」前缀、学号三条路都试一遍，只有唯一命中才采纳。
    """
    alias: dict[str, str] = {}
    for name in NAMES:
        alias[name] = name
        if "·" in name:
            alias[name.split("·")[0]] = name
    long_first = sorted(alias.items(), key=lambda kv: len(kv[0]), reverse=True)

    out: dict[str, str] = {}
    for member in members or []:
        if not isinstance(member, dict):
            continue
        uid = str(member.get("user_id") or member.get("uin") or "").strip()
        if not uid or not uid.isdigit():
            continue
        hits: set[str] = set()
        for field in ("card", "group_cardname", "nickname", "nick"):
            text = str(member.get(field) or "")
            if not text:
                continue
            for sid, name in ROSTER:
                if sid and sid in text:
                    hits.add(name)
            for piece, name in long_first:
                if piece and piece in text:
                    hits.add(name)
        if len(hits) == 1:
            out[uid] = hits.pop()
    return out


def parse_mark(text: str) -> list[tuple[str, str]] | None:
    """解析登记语句，返回 [(真名, 状态), ...]；不是登记语句则返回 None。

    支持：
        张三不在
        张三、李四不在              多人同一状态
        张三和李四请假              用「和/跟/与/及」连接
        张三请假，李四迟到           各自不同状态
        王五今天请假                中间夹时间词
        张三请假，去校医院了         后面跟解释，忽略
    只要句子里出现了名单上的人却接不上动词，整句判 None，避免把闲聊当登记。
    """
    rest = (text or "").strip()
    if not rest:
        return None

    out: list[tuple[str, str]] = []
    while rest:
        stripped = _LEAD_SEP.sub("", rest)
        if stripped == rest and out:
            # 紧贴着动词后面还剩汉字：不是名字开头就是「了吗/的」这类疑问或半句，
            # 整句判不认，避免「张三请假了吗」被记成请假。
            if not _NAME_RE.match(rest):
                return None
        rest = stripped
        if not rest:
            break
        m = RE_ONE.match(rest)
        if not m:
            break
        names = [ID_TO_NAME.get(n, n) for n in _NAME_RE.findall(m.group("names"))]
        if not names:
            break
        status = VERB_STATUS[m.group("verb")]
        out.extend((n, status) for n in names)
        rest = rest[m.end():]

    if not out:
        return None
    # 没吃下去的尾巴里如果还有名单上的人，说明认得不全，宁可整句不记
    if _NAME_RE.search(rest):
        return None
    seen: dict[str, str] = {}
    for name, status in out:
        seen.setdefault(name, status)
    return list(seen.items())


def status_map(
    records: Iterable[dict],
    day: date,
    default_absent: Iterable[str] = (),
) -> dict[str, str]:
    """算出某天每人状态：先铺默认值，再按记录顺序覆盖。"""
    default_absent = set(default_absent)
    base = {n: (ABSENT if n in default_absent else PRESENT) for n in NAMES}
    rows = dict(base)
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("date") or "") != day.isoformat():
            continue
        if rec.get("action") == "reset":
            rows = dict(base)
            continue
        who = str(rec.get("who") or "")
        st = str(rec.get("status") or "")
        if who in rows and st in STATUS_LABEL:
            rows[who] = st
    return rows


def summarize(rows: dict[str, str], title: str = "10班早自习") -> str:
    """生成给负责人看的单行考勤文本，格式与考勤登记表导出保持一致。"""
    total = len(NAMES)
    absent = [n for n in NAMES if rows.get(n) == ABSENT]
    leave = [n for n in NAMES if rows.get(n) == LEAVE]
    late = [n for n in NAMES if rows.get(n) == LATE]
    # 迟到算实到
    present = total - len(absent) - len(leave)

    def nm(xs: list[str]) -> str:
        return "、".join(xs) if xs else "无"

    return (
        f"{title}应到{total}人，实到{present}人；"
        f"请假{len(leave)}人（{nm(leave)}），"
        f"缺勤{len(absent)}人（{nm(absent)}），"
        f"迟到{len(late)}人（{nm(late)}）"
    )


def detail_lines(rows: dict[str, str]) -> list[str]:
    """异常名单明细，一行一个状态。"""
    lines: list[str] = []
    for st in (ABSENT, LEAVE, LATE):
        who = [n for n in NAMES if rows.get(n) == st]
        if who:
            lines.append(f"{STATUS_LABEL[st]}：{'、'.join(who)}")
    return lines


def _selftest() -> None:
    today = date(2026, 12, 10)
    fails: list[str] = []

    def check(cond: bool, label: str) -> None:
        if not cond:
            fails.append(label)

    # 1. 名单完整性（人数由名单文件决定，不写死）
    check(len(NAMES) >= 3, f"名单至少 3 人才能自检，实际 {len(NAMES)}")
    check(len(set(NAMES)) == len(NAMES), "名单有重名")
    if len(NAMES) < 3:
        print("SELFTEST FAILED")
        print("  - 名单不足 3 人，其余用例无法构造")
        raise SystemExit(1)
    A, B, C3 = NAMES[0], NAMES[1], NAMES[2]
    AID = NAME_TO_ID[A]
    total = len(NAMES)

    # 2. 登记语句识别（返回 [(真名, 状态), ...]）
    cases = [
        (f"{A}不在", [(A, ABSENT)]),
        (f"{B}不在", [(B, ABSENT)]),
        (f"{C3}请假", [(C3, LEAVE)]),
        (f"{C3}请假了", [(C3, LEAVE)]),
        (f"{B}迟到", [(B, LATE)]),
        (f"{A}、{B}不在", [(A, ABSENT), (B, ABSENT)]),
        (f"{A} {B}不在", [(A, ABSENT), (B, ABSENT)]),
        (f"{AID}不在", [(A, ABSENT)]),
        (f"{A}在", [(A, PRESENT)]),
        (f"{A}不在了", [(A, ABSENT)]),
        # 连接词 / 时间词 / 各自状态 / 后跟解释
        (f"{A}和{B}请假", [(A, LEAVE), (B, LEAVE)]),
        (f"{A}跟{B}都请假", [(A, LEAVE), (B, LEAVE)]),
        (f"{A}、{B}都请假", [(A, LEAVE), (B, LEAVE)]),
        (f"{A}请假，{B}请假", [(A, LEAVE), (B, LEAVE)]),
        (f"{A}请假 {B}请假", [(A, LEAVE), (B, LEAVE)]),
        (f"{A}请假，{B}迟到", [(A, LEAVE), (B, LATE)]),
        (f"{C3}今天请假", [(C3, LEAVE)]),
        (f"{C3}请了假", [(C3, LEAVE)]),
        (f"{A}请假，去校医院了", [(A, LEAVE)]),
        (f"{C3}请假，{B}不在", [(C3, LEAVE), (B, ABSENT)]),
    ]
    for text, want in cases:
        got = parse_mark(text)
        check(got == want, f"{text} 解析错：{got!r} != {want!r}")

    # 3. 不该误命中
    for text in (
        "我在", "他在哪", f"{A}在不在", "今天请假有哪些", "考试在什么时候",
        A, f"{A}呢", f"请假的是{A}", f"{A}请假了吗", f"{A}到了吗",
        "今天好累啊", f"{B}和{C3}谁请假了",
    ):
        check(parse_mark(text) is None, f"误命中：{text}")

    # 3.5 日期词与同学自助请假
    check(day_hint("我明天请假", today) == date(2026, 12, 11), "明天应 +1 天")
    check(day_hint("我后天请假", today) == date(2026, 12, 12), "后天应 +2 天")
    check(day_hint("我请假", today) == today, "没说日子应是今天")
    check(day_hint("我今天请假", today) == today, "今天应是今天")
    check(parse_mark(f"{A}明天请假") == [(A, LEAVE)], "名字后接明天")
    check(parse_mark(f"{A}后天请假") == [(A, LEAVE)], "名字后接后天")
    check(is_self_leave("我请假"), "自助：我请假")
    check(is_self_leave("我请个假"), "自助：我请个假")
    check(is_self_leave("我明天请假"), "自助：请+假都在")
    check(is_self_leave("请假"), "自助：只说请假")
    check(not is_self_leave("明天有假"), "自助：只有假不算")
    check(not is_self_leave("请问几点上课"), "自助：只有请不算")
    check(not is_self_leave("老师好假"), "自助：只有假不算")
    check(not is_self_leave("假如明天放假"), "自助：假如不算")
    check(not is_self_leave("今天食堂好难吃"), "自助：无关话不算")

    # 4. 默认值：名单前两人记为缺勤，其余算到
    rows = status_map([], today, [A, B])
    check(rows[C3] == PRESENT, "默认应为到")
    check(rows[A] == ABSENT, f"{A}默认应为缺勤")
    check(rows[B] == ABSENT, f"{B}默认应为缺勤")

    txt = summarize(rows)
    check(f"应到{total}人" in txt, f"应到人数错：{txt}")
    check(f"实到{total - 2}人" in txt, f"实到人数错：{txt}")
    check(f"缺勤2人（{A}、{B}）" in txt, f"缺勤名单错：{txt}")
    check("请假0人（无）" in txt, f"请假应为无：{txt}")

    # 5. 覆盖：A 来了 + C3 请假 -> 缺勤 1、请假 1、实到 total-2
    recs = [
        {"date": "2026-12-10", "who": C3, "status": LEAVE},
        {"date": "2026-12-10", "who": A, "status": PRESENT},
    ]
    rows = status_map(recs, today, [A, B])
    txt = summarize(rows)
    check(f"实到{total - 2}人" in txt, f"实到应 {total - 2}：{txt}")
    check(f"请假1人（{C3}）" in txt, f"请假名单错：{txt}")
    check(f"缺勤1人（{B}）" in txt, f"缺勤名单错：{txt}")

    # 6. 其它日期不串
    rows = status_map(recs, date(2026, 12, 9), [A, B])
    check(rows[C3] == PRESENT, "12-09 不应受 12-10 记录影响")

    # 7. 重置
    recs2 = recs + [{"date": "2026-12-10", "action": "reset"}]
    rows = status_map(recs2, today, [A, B])
    check(rows[C3] == PRESENT, "reset 之后应回默认")

    # 8. 日期解析
    check(parse_day("", today) == today, "空串应为今天")
    check(parse_day("昨天", today) == date(2026, 12, 9), "昨天错")
    check(parse_day("12-09", today) == date(2026, 12, 9), "12-09 错")
    check(parse_day("2026-12-09", today) == date(2026, 12, 9), "完整日期错")
    check(parse_day("查看", today) is None, "未知参数应返回 None")

    # 9. 命令正则
    m = RE_CMD.match("/考勤")
    check(m is not None and m.group("arg").strip() == "", "/考勤 应匹配空参数")
    m = RE_CMD.match("/考勤 12-09")
    check(m is not None and m.group("arg").strip() == "12-09", "/考勤 12-09 参数错")

    if fails:
        print("SELFTEST FAILED")
        for f in fails:
            print("  -", f)
        raise SystemExit(1)
    print(f"SELFTEST OK  ({len(NAMES)} 人)")
    print("样例：", summarize(status_map([], today, [A, B])))


if __name__ == "__main__":
    _selftest()
