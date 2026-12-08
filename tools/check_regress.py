#!/usr/bin/env python3
"""回归自检：扫 MaiBot 当天的日志，看那几条固定验收台词有没有真的跑通。

只读日志，不改任何东西。没有出现的项不一定坏了，可能只是这次没发那句话。

用法:
    python tools/check_regress.py
    python tools/check_regress.py --date 2026-12-08
    python tools/check_regress.py --log-dir "D:/Github Apps/MaiBot/logs"
"""

from __future__ import annotations

import argparse
import glob
import json
from datetime import datetime
from pathlib import Path

# (显示名, 验收台词, 日志 logger 关键字, event 关键字之一)
CHECKS = [
    ("鸡汤工具", "来句鸡汤", "dyf_jitang", ("取到",)),
    ("语音合成", "发条语音", "voice_impl", ("合成完成",)),
    ("说说发布", "发条说说，配句鸡汤", "maizone", ("发布说说ID",)),
    ("跨群代发", "@群号 内容", "dyf_cross_chat", ("已发到", "代发")),
    ("派活任务", "派个任务：…", "dyf_agent_bridge", ("已删除上一轮会话", "已发送产物")),
    ("记忆写入", "记住…", "dyf_memory", ("写入",)),
]


def scan(log_dir: Path, date: str) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = {name: [] for name, *_ in CHECKS}
    for path in sorted(glob.glob(str(log_dir / f"app_{date.replace('-', '')}_*.log.jsonl"))):
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                logger = rec.get("logger_name") or rec.get("logger") or ""
                event = rec.get("event") or ""
                stamp = (rec.get("timestamp") or "")[11:19]
                for name, _phrase, logger_key, event_keys in CHECKS:
                    if logger_key in logger and any(k in event for k in event_keys):
                        hits[name].append(stamp)
    return hits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log-dir", default="D:/Github Apps/MaiBot/logs")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    args = ap.parse_args()

    hits = scan(Path(args.log_dir), args.date)
    print(f"回归自检 {args.date}")
    print("-" * 58)
    missing = []
    for name, phrase, _l, _e in CHECKS:
        times = hits[name]
        mark = "OK " if times else "-- "
        last = times[-1] if times else "（没跑过）"
        print(f"{mark}{name:6s} {len(times):3d} 次   最近 {last:8s}  「{phrase}」")
        if not times:
            missing.append(name)
    print("-" * 58)
    print("全部跑过" if not missing else "缺：" + "、".join(missing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
