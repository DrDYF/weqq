#!/usr/bin/env python3
"""每日一言：拉一条毒鸡汤。

只用标准库，强制直连（不走系统代理），带超时和本地兜底。
给 DSH 的定时任务调用，也可以手动跑。

用法:
    python daily_quote.py            # 打印一条
    python daily_quote.py --json     # 输出 {"text": "..."}
"""

from __future__ import annotations

import json
import random
import sys
import urllib.request

API = "https://v2.xxapi.cn/api/dujitang"
TIMEOUT = 6

# 接口挂了就用这些，别让定时任务因为一句话断掉
FALLBACK = [
    "有钱能买来幸福吗？不能，有钱本身就是幸福。",
    "努力不一定成功，但不努力一定很轻松。",
    "我不是那种落井下石的人，我是直接把井封了。",
    "今天的事今天做，明天的事明天再说。",
    "别人都在拼命，你在拼命刷手机，大家都挺拼的。",
]


def fetch() -> str:
    # 空 ProxyHandler：明确不走环境里的 http_proxy
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        API, headers={"User-Agent": "weqq-daily-quote/1.0"}
    )
    with opener.open(req, timeout=TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    if payload.get("code") != 200:
        raise RuntimeError(f"接口返回异常: {payload.get('code')} {payload.get('msg')}")
    text = (payload.get("data") or "").strip()
    if not text:
        raise RuntimeError("接口返回空内容")
    return text


def main() -> int:
    try:
        text = fetch()
    except Exception as exc:  # noqa: BLE001 - 兜底优先，不抛给调用方
        print(f"[warn] 拉取失败({type(exc).__name__}: {exc})，用本地文案", file=sys.stderr)
        text = random.choice(FALLBACK)

    if "--json" in sys.argv:
        print(json.dumps({"text": text}, ensure_ascii=False))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
