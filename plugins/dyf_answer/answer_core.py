# -*- coding: utf-8 -*-
"""dyf.answer 的纯逻辑：命令解析、md 生成、检索、过期清理。

不依赖 MaiBot SDK，可单独 python answer_core.py 自检。
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable

VIS_PUBLIC = "public"
VIS_PRIVATE = "private"

# /存答案 12-10 线性代数 第三章习题 | 答案是 ...
RE_SAVE = re.compile(r"^[/／]存答案(?P<private>私)?\s+(?P<rest>.+)$", re.S)
# /答案 + /答案列表 + /答案删
RE_QUERY = re.compile(r"^[/／]答案(?P<sub>列表|删|清空|查询|改名)?\s*(?P<rest>.*)$", re.S)

_DATE_FULL = re.compile(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})日?")
_DATE_SHORT = re.compile(r"(\d{1,2})[-./月](\d{1,2})日?")


def parse_day(token: str, today: date | None = None) -> date | None:
    today = today or date.today()
    text = (token or "").strip()
    if not text:
        return today
    if text in ("今天", "今日", "今天的"):
        return today
    if text in ("昨天", "昨日", "昨天的"):
        return today - timedelta(days=1)
    if text in ("明天", "明日的"):
        return today + timedelta(days=1)
    m = _DATE_FULL.fullmatch(text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _DATE_SHORT.fullmatch(text)
    if m:
        try:
            return date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def make_id(day: date, subject: str, title: str, body: str = "") -> str:
    raw = "%s|%s|%s|%s" % (day.isoformat(), subject, title, str(body or "")[:80])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def clean_title(raw: str, limit: int = 40) -> str:
    """把从正文里抠出来的标题洗干净。

    同学发来的答案五花八门，标题位置经常混进 Markdown 记号、`By 某人`、
    多余空白。洗不干净宁可返回空串，让上层用「科目+序号」兜底。
    """
    text = str(raw or "").strip()
    text = re.sub(r"[#*_`~>]+", "", text)
    text = re.sub(r"\bBy\s+[A-Za-z0-9_.\-]+", "", text, flags=re.I)
    text = re.sub(r"作者[:：]\s*\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip(" -—|:：")
    if not re.search(r"[\u4e00-\u9fa5A-Za-z0-9]", text):
        return ""
    return text[:limit].strip()


def parse_save(text: str, today: date | None = None) -> dict[str, Any] | None:
    """解析录入命令。

    格式：/存答案 <日期> <科目> [标题] [| 正文]，没写竖线时第一个换行之后算正文。
    兼容从别处粘过来、前面带「1. 甲某」这类前缀的写法：在标题行里找第一个像日期的
    token，它前面的都当噪音忽略；整行一个日期都没有就按今天存，第一个词当科目。
    """
    m = RE_SAVE.match((text or "").strip())
    if not m:
        return None
    visibility = VIS_PRIVATE if m.group("private") else VIS_PUBLIC
    rest = m.group("rest")

    if "|" in rest:
        head, body = rest.split("|", 1)
    else:
        lines = rest.split("\n", 1)
        head = lines[0]
        body = lines[1] if len(lines) > 1 else ""
    body = body.strip()

    tokens = [x for x in re.split(r"\s+", head.strip()) if x]
    if not tokens:
        return None

    day: date | None = None
    start = 0
    for index, token in enumerate(tokens):
        parsed = parse_day(token, today)
        if parsed is not None:
            day = parsed
            start = index + 1
            break
    if day is None:
        day = today or date.today()
        start = 0

    if start >= len(tokens):
        return None
    subject = tokens[start].strip()
    if not subject:
        return None
    title = clean_title(" ".join(tokens[start + 1:]))
    if not body:
        return None

    return {
        "day": day,
        "subject": subject,
        "title": title,
        "body": body,
        "visibility": visibility,
        "id": make_id(day, subject, title, body),
    }


def build_markdown(record: dict[str, Any], author: str = "By DYF-Bot") -> str:
    day = str(record.get("date") or "")
    subject = str(record.get("subject") or "")
    title = str(record.get("title") or "")
    body = str(record.get("body") or "").strip()
    return (
        "# %s\n\n"
        "- 日期：%s\n"
        "- 科目：%s\n"
        "- 作者：%s\n\n"
        "---\n\n"
        "%s\n"
    ) % (title, day, subject, author, body)


def _norm(text: str) -> str:
    return re.sub(r"[\s\-_·、,，.。()（）]+", "", str(text or "")).lower()


# 同学嘴上说的是缩写，库里存的是全名，两边都要能对上
SUBJECT_ALIASES = {
    "线代": "线性代数",
    "高数": "高等数学",
    "数分": "数学分析",
    "概统": "概率统计",
    "概率论": "概率统计",
    "大物": "大学物理",
    "计网": "计算机网络",
    "马原": "马克思主义基本原理",
    "近代史": "中国近现代史纲要",
    "大英": "大学英语",
}


def _expand(text: str) -> set[str]:
    """把一个科目词展开成 {原样, 全名, 缩写}。"""
    norm = _norm(text)
    if not norm:
        return set()
    out = {norm}
    alias = SUBJECT_ALIASES.get(norm)
    if alias:
        out.add(_norm(alias))
    for short, full in SUBJECT_ALIASES.items():
        if norm == _norm(full):
            out.add(_norm(short))
    return out


def match_records(
    records: Iterable[dict[str, Any]],
    subject: str = "",
    day: date | None = None,
    visibility: str = "",
    include_private: bool = False,
) -> list[dict[str, Any]]:
    """按科目/日期筛记录；visibility 为空表示不限（受 include_private 约束）。"""
    want = _expand(subject)
    out: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        vis = str(rec.get("visibility") or VIS_PUBLIC)
        if not include_private and vis != VIS_PUBLIC:
            continue
        if visibility and vis != visibility:
            continue
        if day is not None and str(rec.get("date")) != day.isoformat():
            continue
        have = _expand(rec.get("subject") or "") | _expand(rec.get("title") or "")
        if want and not (want & have):
            continue
        out.append(rec)
    out.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("saved_at") or "")), reverse=True)
    return out


def prune(
    records: Iterable[dict[str, Any]], now: datetime | None = None, days: int = 7
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 saved_at 判断过期，返回 (保留, 过期)。saved_at 缺失的一律保留。"""
    now = now or datetime.now()
    deadline = now - timedelta(days=max(1, int(days)))
    keep: list[dict[str, Any]] = []
    drop: list[dict[str, Any]] = []
    for rec in records:
        raw = str(rec.get("saved_at") or "").strip()
        if not raw:
            keep.append(rec)
            continue
        try:
            saved = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            keep.append(rec)
            continue
        (drop if saved < deadline else keep).append(rec)
    return keep, drop


def safe_filename(record: dict[str, Any]) -> str:
    def clean(text: str, limit: int = 30) -> str:
        text = re.sub(r'[\\/:*?"<>|\s]+', "_", str(text or "")).strip("_")
        return text[:limit] or "未命名"

    return "%s_%s_%s.md" % (
        str(record.get("date") or ""),
        clean(record.get("subject")),
        clean(record.get("title")),
    )


def _selftest() -> None:
    today = date(2026, 12, 10)
    fails: list[str] = []

    def check(cond: bool, label: str) -> None:
        if not cond:
            fails.append(label)

    # 录入解析
    got = parse_save("/存答案 12-10 线性代数 第三章习题 | 1.A 2.B 3.C", today)
    check(got is not None, "标准格式应解析成功")
    if got:
        check(got["day"] == date(2026, 12, 10), "日期解析错")
        check(got["subject"] == "线性代数", "科目解析错")
        check(got["title"] == "第三章习题", "标题解析错")
        check(got["body"] == "1.A 2.B 3.C", "正文解析错")
        check(got["visibility"] == VIS_PUBLIC, "默认应 public")

    got = parse_save("/存答案私 2026-12-10 高数 期中 | 答案X", today)
    check(got is not None and got["visibility"] == VIS_PRIVATE, "私有命令应标 private")

    got = parse_save("/存答案 12-10 线性代数 | 只有科目没标题", today)
    check(got is not None and got["title"] == "", "缺标题应留空交给上层兜底")

    # 标题清洗：答案原文里常混进 markdown 和 By 署名
    check(clean_title("# 第二套题答案汇总 By Dr_DYF") == "第二套题答案汇总", "去 # 和 By 失败")
    check(clean_title("**第一套 期末词汇**") == "第一套 期末词汇", "去 markdown 失败")
    check(clean_title("###") == "", "纯符号应返回空")
    check(len(clean_title("字" * 80)) <= 40, "超长标题应截断")

    # 不该通过
    for bad in (
        "/存答案 12-10",
        "/存答案 12-10 线性代数 标题",
        "/答案 线性代数",
    ):
        check(parse_save(bad, today) is None, "不该解析：%s" % bad)

    # 粘贴带前缀：日期前面有「1. 甲某」这类噪音
    got = parse_save("/存答案 1. 甲某 12-10 英语 期末词汇 第一部分 | x", today)
    check(got is not None, "带前缀应能解析")
    if got:
        check(got["day"] == date(2026, 12, 10), "带前缀日期错：%s" % got["day"])
        check(got["subject"] == "英语", "带前缀科目错：%s" % got["subject"])
        check(got["title"] == "期末词汇 第一部分", "带前缀标题错：%s" % got["title"])

    # 没写日期 -> 默认今天，第一个词当科目
    got = parse_save("/存答案 英语 期末词汇 | x", today)
    check(got is not None and got["day"] == today and got["subject"] == "英语", "无日期应默认今天")

    # 没写竖线 -> 第一个换行之后算正文
    got = parse_save("/存答案 12-10 英语 期末词汇\n1. **A. accumulate**\n2. **B. blanketed**", today)
    check(got is not None, "换行正文应能解析")
    if got:
        check(got["body"].startswith("1. **A. accumulate**"), "换行正文错：%r" % got["body"][:40])
        check(got["title"] == "期末词汇", "换行时标题错：%s" % got["title"])

    # md 格式
    rec = {"date": "2026-12-10", "subject": "线性代数", "title": "第三章习题", "body": "1.A"}
    md = build_markdown(rec)
    check(md.startswith("# 第三章习题"), "md 标题错")
    check("作者：By DYF-Bot" in md, "md 缺作者行")
    check("- 日期：2026-12-10" in md, "md 缺日期行")
    check("1.A" in md, "md 缺正文")

    # 检索
    recs = [
        {"id": "1", "date": "2026-12-10", "subject": "线性代数", "title": "第三章习题",
         "visibility": "public", "saved_at": "2026-12-10 09:00:00"},
        {"id": "2", "date": "2026-12-10", "subject": "线性代数", "title": "教师版",
         "visibility": "private", "saved_at": "2026-12-10 09:10:00"},
        {"id": "3", "date": "2026-12-09", "subject": "高等数学", "title": "期中",
         "visibility": "public", "saved_at": "2026-12-09 20:00:00"},
    ]
    hits = match_records(recs, subject="线代")
    check(len(hits) == 1 and hits[0]["id"] == "1", "同学只该看到 public 那条")
    hits = match_records(recs, subject="线性代数", include_private=True)
    check(len(hits) == 2, "主人应看到 public+private")
    hits = match_records(recs, subject="线性代数", day=date(2026, 12, 9))
    check(len(hits) == 0, "日期过滤错")
    hits = match_records(recs, subject="高数")
    check(len(hits) == 1 and hits[0]["id"] == "3", "「高数」应命中「高等数学」")

    # 过期清理
    now = datetime(2026, 12, 10, 12, 0, 0)
    keep, drop = prune(recs, now, 7)
    check(len(keep) == 3 and len(drop) == 0, "7 天内不该删")
    keep, drop = prune(recs, datetime(2026, 12, 18, 0, 0, 0), 7)
    check(len(drop) == 3, "超 7 天应全删，实际 %d" % len(drop))

    # 文件名
    name = safe_filename(rec)
    check(name == "2026-12-10_线性代数_第三章习题.md", "文件名错：%s" % name)

    if fails:
        print("SELFTEST FAILED")
        for f in fails:
            print("  -", f)
        raise SystemExit(1)
    print("ANSWER SELFTEST OK")


if __name__ == "__main__":
    _selftest()
