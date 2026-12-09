# -*- coding: utf-8 -*-
"""dyf.news —— 每天早上的 AI/计算机行业新闻简报。

流程：抓若干 RSS → 关键词筛 → 去掉最近发过的 → 交给模型写一句总结和每条摘要 →
拼成简报发到指定群。抓不到/模型挂了就用 RSS 原文兜底，绝不空手。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0.0"

DEFAULT_FEEDS = [
    "https://www.ithome.com/rss/",
    "https://www.qbitai.com/feed",
    "https://www.geekpark.net/rss",
    "https://www.oschina.net/news/rss",
    "https://sspai.com/feed",
    "https://www.tmtpost.com/rss",
    "https://www.leiphone.com/feed",
]

DEFAULT_KEYWORDS = [
    "AI", "大模型", "模型", "芯片", "算力", "GPU", "LLM", "开源", "算法",
    "机器人", "具身", "智能体", "编程", "代码", "训练", "推理", "英伟达",
    "OpenAI", "DeepSeek", "谷歌", "微软", "字节", "阿里", "腾讯", "华为", "小米",
]

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean(text: str, limit: int = 300) -> str:
    text = html.unescape(_TAG_RE.sub(" ", text or ""))
    return _WS_RE.sub(" ", text).strip()[:limit]


def _http(url: str, timeout: int = 12) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; dyf-news/1.0)"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return response.read()


def fetch_feed(url: str, limit: int = 30) -> list[dict[str, str]]:
    try:
        raw = _http(url)
        # 不少 RSS 带未转义的 & 或控制字符，先洗一遍再解析
        raw = re.sub(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", b"&amp;", raw)
        raw = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", raw)
        root = ElementTree.fromstring(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[dyf.news] 抓取失败 %s：%s", url, exc)
        return []
    rows = []
    for item in root.iter("item"):
        title = _clean(item.findtext("title") or "", 120)
        link = (item.findtext("link") or "").strip()
        desc = _clean(item.findtext("description") or "", 400)
        if title and link:
            rows.append({"title": title, "link": link, "desc": desc})
        if len(rows) >= limit:
            break
    return rows


def fetch_github_html(limit: int = 5) -> list[dict[str, Any]]:
    """接口限流时的兜底：直接解析 GitHub Trending 周榜页面。"""
    url = "https://github.com/trending?since=weekly"
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=20) as response:
            page = response.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[dyf.news] Trending 页面也失败：%s", exc)
        return []
    rows: list[dict[str, Any]] = []
    for block in re.split(r'<article class="Box-row"', page)[1:]:
        repo = re.search(r'href="/([\w.-]+/[\w.-]+)"', block)
        if not repo:
            continue
        stars = re.search(r'([\d,]+)\s*</a>\s*</span>', block)
        desc = re.search(r'<p class="col-9[^"]*">\s*(.*?)\s*</p>', block, re.S)
        rows.append(
            {
                "full_name": repo.group(1),
                "url": f"https://github.com/{repo.group(1)}",
                "desc": _clean(desc.group(1), 90) if desc else "",
                "stars": int((stars.group(1) if stars else "0").replace(",", "") or 0),
                "lang": "",
            }
        )
        if len(rows) >= limit:
            break
    return rows


def fetch_github_search(query_text: str, limit: int = 20, token: str = "") -> list[dict[str, Any]]:
    """GitHub 搜索接口的通用入口。"""
    query = urllib.parse.quote(query_text)
    url = f"https://api.github.com/search/repositories?q={query}&sort=stars&order=desc&per_page={limit}"
    headers = {"User-Agent": "dyf-news/1.0", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[dyf.news] GitHub 搜索失败（%s）", exc)
        return []
    rows = []
    for item in data.get("items") or []:
        rows.append(
            {
                "full_name": str(item.get("full_name") or ""),
                "url": str(item.get("html_url") or ""),
                "desc": _clean(str(item.get("description") or ""), 90),
                "stars": int(item.get("stargazers_count") or 0),
                "lang": str(item.get("language") or ""),
            }
        )
    return rows


def chat_once(base: str, key: str, model: str, prompt: str, max_tokens: int = 1200, timeout: int = 90) -> str:
    """直连 OpenAI 兼容接口（硅基流动），不经过宿主的模型路由。

    这样小任务能用免费模型，不去占主模型额度，也不用改 MaiBot 的模型注册表。
    """
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": max_tokens,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8", "replace"))
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"没有 choices：{str(data)[:120]}")
    return str((choices[0].get("message") or {}).get("content") or "")


def fetch_github_pool(mode: str, limit: int = 20, token: str = "") -> list[dict[str, Any]]:
    """三种口味轮着来，免得每次都是同一批仓库。"""
    today = datetime.now()
    if mode == "trending":
        return fetch_github_html(limit)
    if mode == "active":
        since = (today - timedelta(days=3)).strftime("%Y-%m-%d")
        return fetch_github_search(f"pushed:>{since} stars:>200", limit, token)
    since = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    return fetch_github_search(f"created:>{since} stars:>30", limit, token)


class MetaSection(PluginConfigBase):
    __ui_label__ = "插件信息"

    config_version: str = Field(default=CONFIG_SCHEMA_VERSION, description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class NewsSection(PluginConfigBase):
    __ui_label__ = "早报"

    group_id: str = Field(default="1105779714", description="发到哪个群（群号）")
    send_time: str = Field(default="07:30", description="每天几点发，HH:MM")
    top_n: int = Field(default=5, description="最多几条新闻")
    title_prefix: str = Field(default="【AI前沿】", description="标题前缀")
    feeds_per_run: int = Field(default=5, description="每期抓几个源（从 feeds 里随机选）")
    feeds: list[str] = Field(default_factory=lambda: list(DEFAULT_FEEDS), description="RSS 源")
    keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_KEYWORDS), description="筛选关键词")
    state_file: str = Field(default="", description="已发链接记录，留空用默认位置")
    use_llm: bool = Field(default=True, description="是否让模型写总结和摘要")
    github_token: str = Field(default="", description="GitHub token（提高接口限额，留空=匿名）")
    llm_base_url: str = Field(default="https://api.siliconflow.cn/v1", description="小任务用的 OpenAI 兼容接口")
    llm_api_key: str = Field(default="", description="小任务模型的 key；留空则走宿主模型")
    llm_model: str = Field(default="Qwen/Qwen3-8B", description="小任务模型名（免费档）")
    gh_cache_minutes: int = Field(default=30, description="/gh 结果缓存多少分钟")


class Config(PluginConfigBase):
    plugin: MetaSection = Field(default_factory=MetaSection)
    news: NewsSection = Field(default_factory=NewsSection)


class NewsPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}
        self._task: asyncio.Task[Any] | None = None
        self._gh_cache: tuple[float, str] = (0.0, "")

    async def on_load(self) -> None:
        logger.info("[dyf.news] 已加载 v%s", PLUGIN_VERSION)
        self._task = asyncio.create_task(self._loop())

    async def on_unload(self) -> None:
        if self._task:
            self._task.cancel()
        logger.info("[dyf.news] 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._cfg = config_data or {}

    # ------------------------------------------------------------------ 配置
    def _section(self) -> dict[str, Any]:
        if self._cfg:
            return dict(self._cfg.get("news") or {})
        try:
            data = self.get_plugin_config_data()
        except Exception:  # noqa: BLE001
            return {}
        if isinstance(data, dict) and data:
            self._cfg = data
            return dict(data.get("news") or {})
        return {}

    async def _llm(self, prompt: str, max_tokens: int = 1200) -> str:
        """先用免费模型直连；没配 key 或失败才退回宿主默认模型。"""
        sec = self._section()
        base = str(sec.get("llm_base_url") or "").strip()
        key = str(sec.get("llm_api_key") or "").strip()
        model = str(sec.get("llm_model") or "").strip()
        if base and key and model:
            try:
                return await asyncio.to_thread(chat_once, base, key, model, prompt, max_tokens)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dyf.news] 免费模型调用失败（%s），改走宿主", exc)
        try:
            resp = await self.ctx.call_capability("llm.generate", prompt=prompt, temperature=0.3, max_tokens=max_tokens)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dyf.news] 宿主模型也失败：%s", exc)
            return ""
        if isinstance(resp, str):
            return resp
        if isinstance(resp, dict):
            for name in ("text", "content", "response", "result", "answer", "data"):
                value = resp.get(name)
                if isinstance(value, str) and value.strip():
                    return value
        return ""

    def _gh_seen_path(self) -> Path:
        return Path(r"C:/Users/Dr_DYF/Desktop/UESTC/Agent/日程/gh_seen.json")

    def _gh_seen(self) -> set[str]:
        try:
            data = json.loads(self._gh_seen_path().read_text(encoding="utf-8"))
            return {str(x) for x in data} if isinstance(data, list) else set()
        except Exception:  # noqa: BLE001
            return set()

    def _save_gh_seen(self, names: list[str]) -> None:
        merged = list(dict.fromkeys(names + list(self._gh_seen())))[:200]
        try:
            path = self._gh_seen_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dyf.news] 写 gh 记录失败：%s", exc)

    def _state_path(self) -> Path:
        raw = str(self._section().get("state_file") or "").strip()
        return Path(raw) if raw else Path(r"C:/Users/Dr_DYF/Desktop/UESTC/Agent/日程/news_seen.json")

    def _seen(self) -> list[str]:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
            return [str(x) for x in data] if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _save_seen(self, links: list[str]) -> None:
        merged = list(dict.fromkeys(links + self._seen()))[:300]
        try:
            path = self._state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dyf.news] 写状态失败：%s", exc)

    # ------------------------------------------------------------------ 抓取
    def _collect(self) -> list[dict[str, str]]:
        sec = self._section()
        feeds = [str(x) for x in (sec.get("feeds") or DEFAULT_FEEDS)]
        # 每次只抓其中一部分，轮着来，免得天天都是那几家
        per_run = max(1, min(len(feeds), int(sec.get("feeds_per_run") or 5)))
        if per_run < len(feeds):
            feeds = random.sample(feeds, per_run)
        keywords = [str(x).lower() for x in (sec.get("keywords") or DEFAULT_KEYWORDS)]
        seen = set(self._seen())
        bucket: list[dict[str, str]] = []
        for url in feeds:
            for row in fetch_feed(url):
                if row["link"] in seen:
                    continue
                text = (row["title"] + " " + row["desc"]).lower()
                score = sum(1 for kw in keywords if kw and kw in text)
                if score <= 0:
                    continue
                row["score"] = str(score)
                row["source"] = url
                bucket.append(row)
        bucket.sort(key=lambda r: -int(r.get("score") or 0))
        top_n = max(1, int(sec.get("top_n") or 5))
        # 同一个源最多取 2 条，免得整篇都是同一家的稿子
        picked: list[dict[str, str]] = []
        per_source: dict[str, int] = {}
        for row in bucket:
            source = row.get("source") or ""
            if per_source.get(source, 0) >= 2:
                continue
            picked.append(row)
            per_source[source] = per_source.get(source, 0) + 1
            if len(picked) >= top_n:
                break
        return picked

    # ------------------------------------------------------------------ 摘要
    def _llm_prompt(self, rows: list[dict[str, str]]) -> str:
        lines = []
        for i, row in enumerate(rows, 1):
            lines.append(f"{i}. 标题：{row['title']}\n   摘要原文：{row['desc'][:200]}")
        return (
            "你是科技新闻编辑。下面是今天抓到的 AI/计算机行业新闻，请用中文输出 JSON（不要代码块、不要多余文字）：\n"
            '{"summary": "一句话总览今天的主线，60字以内", '
            '"items": [{"i": 1, "digest": "这条新闻的摘要，60字以内，只陈述事实"}]}\n\n'
            + "\n".join(lines)
        )

    async def _summarize(self, rows: list[dict[str, str]]) -> tuple[str, list[str]]:
        """返回 (总体总结, 每条摘要)。模型不可用时用原文兜底。"""
        fallback_digests = [(r["desc"] or r["title"])[:90] for r in rows]
        sec = self._section()
        if not sec.get("use_llm", True):
            return "", fallback_digests
        text = (await self._llm(self._llm_prompt(rows), 1200)).strip()
        if not text:
            return "", fallback_digests
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\n?", "", text).rstrip("`").strip()
        try:
            start = text.index("{")
            end = text.rindex("}") + 1
            data = json.loads(text[start:end])
        except Exception:  # noqa: BLE001
            logger.warning("[dyf.news] 模型输出不是 JSON，用原文兜底：%s", text[:120])
            return "", fallback_digests
        summary = str(data.get("summary") or data.get("总结") or "").strip()
        digests = list(fallback_digests)
        for item in data.get("items") or data.get("列表") or []:
            try:
                idx = int(item.get("i") or item.get("序号")) - 1
            except Exception:  # noqa: BLE001
                continue
            if 0 <= idx < len(digests):
                digests[idx] = str(item.get("digest") or item.get("摘要") or digests[idx]).strip()
        return summary, digests

    # ------------------------------------------------------------------ 组稿
    async def _build(self) -> str:
        sec = self._section()
        rows = self._collect()
        if not rows:
            return ""
        summary, digests = await self._summarize(rows)
        today = datetime.now()
        lines = [f"{sec.get('title_prefix') or '【AI前沿】'}今日({today.month} 月 {today.day} 日) AI 行业新闻 🔆"]
        if summary:
            lines.append(f"✍️ 总结：{summary}")
        lines.append("🧩 新闻列表")
        for i, row in enumerate(rows, 1):
            lines.append(f"{i}、{row['title']}{row['link']}")
            lines.append(f"新闻摘要：{digests[i - 1]}")
        self._save_seen([r["link"] for r in rows])
        return "\n".join(lines)

    # ------------------------------------------------------------------ 发送
    async def _send(self, text: str) -> bool:
        sec = self._section()
        group_id = str(sec.get("group_id") or "").strip()
        if not group_id:
            logger.warning("[dyf.news] 没配群号")
            return False
        try:
            found = await self.ctx.chat.get_stream_by_group_id(group_id, platform="qq")
            stream_id = ""
            if isinstance(found, dict):
                stream_id = str(found.get("stream_id") or found.get("session_id") or "")
            if not stream_id:
                opened = await self.ctx.chat.open_session(platform="qq", chat_type="group", group_id=group_id)
                stream_id = str((opened or {}).get("stream_id") or "")
            if not stream_id:
                logger.warning("[dyf.news] 找不到群 %s 的流", group_id)
                return False
            await self.ctx.send.text(text, stream_id)
            logger.info("[dyf.news] 已发早报到 %s（%d 字）", group_id, len(text))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[dyf.news] 发送失败：%s", exc)
            return False

    async def publish(self, stream_id: str = "") -> bool:
        text = await self._build()
        if not text:
            logger.info("[dyf.news] 今天没抓到符合条件的新闻，跳过")
            return False
        if stream_id:
            # 谁发 /news 就发给谁：私聊回私聊，群里回那个群
            try:
                await self.ctx.send.text(text, stream_id)
                logger.info("[dyf.news] 已把早报发给 %s（%d 字）", stream_id, len(text))
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dyf.news] 发送到 %s 失败：%s", stream_id, exc)
                return False
        return await self._send(text)

    # ------------------------------------------------------------------ 定时
    def _next_run(self) -> datetime:
        raw = str(self._section().get("send_time") or "07:30")
        try:
            hour, minute = (int(x) for x in raw.split(":"))
        except Exception:  # noqa: BLE001
            hour, minute = 7, 30
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    async def _loop(self) -> None:
        while True:
            try:
                target = self._next_run()
                wait = max(30.0, (target - datetime.now()).total_seconds())
                logger.info("[dyf.news] 下次早报：%s", target.strftime("%m-%d %H:%M"))
                await asyncio.sleep(wait)
                await self.publish()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[dyf.news] 定时循环出错：%s", exc)
                await asyncio.sleep(300)

    async def _gh_summary(self, rows: list[dict[str, Any]]) -> tuple[str, list[str]]:
        """让模型写中文简介。

        提示词照抄早报那套（JSON 输出）——早报能出结果，/gh 用同样的形态成功率最高；
        JSON 解析失败再退回逐行解析。
        """
        # 兜底留空：宁可只列名字和链接，也不贴被截断的英文
        fallback = ["" for _ in rows]

        lines = []
        for i, row in enumerate(rows, 1):
            lines.append(
                f"{i}. {row['full_name']}（{row.get('lang') or '未知语言'}，{row['stars']} star）"
                f"英文简介：{(row.get('desc') or '无')[:80]}"
            )
        prompt = (
            "你是科技媒体编辑。下面是最近 7 天新建、star 涨得最快的 GitHub 仓库，"
            "请用中文输出 JSON（不要代码块、不要多余文字）：\n"
            '{"trend": "一句话概括这批项目在做什么，30字以内", '
            '"items": [{"i": 1, "desc": "40字以内，说清这个仓库是干什么的、适合谁用"}]}\n\n'
            + "\n".join(lines)
        )
        text = (await self._llm(prompt, 2048)).strip()
        if not text:
            return "", fallback
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\n?", "", text).rstrip("`").strip()
        try:
            data = json.loads(text[text.index("{"): text.rindex("}") + 1])
        except Exception:  # noqa: BLE001
            data = None
        if isinstance(data, dict):
            trend = str(data.get("trend") or data.get("趋势") or "").strip()
            digests = list(fallback)
            for item in data.get("items") or data.get("列表") or []:
                try:
                    idx = int(item.get("i") or item.get("序号")) - 1
                except Exception:  # noqa: BLE001
                    continue
                if 0 <= idx < len(digests):
                    digests[idx] = str(item.get("desc") or item.get("简介") or item.get("描述") or digests[idx]).strip()
            return trend, digests

        # 退路：逐行 `趋势|…` / `1|…`
        trend = ""
        digests = list(fallback)
        for raw in text.splitlines():
            line = raw.strip().strip("*` ")
            if not line:
                continue
            if line.startswith("趋势") and re.search(r"[|｜]", line):
                trend = re.split(r"[|｜]", line, 1)[1].strip()
                continue
            match = re.match(r"^(\d+)\s*[.、|｜:：]\s*(.+)$", line)
            if match:
                idx = int(match.group(1)) - 1
                if 0 <= idx < len(digests):
                    digests[idx] = match.group(2).strip()
        if not trend and digests == fallback:
            logger.warning("[dyf.news] GitHub 概括解析失败：%s", text[:120])
        return trend, digests

    async def _gh_text(self) -> str:
        import time as _time

        sec = self._section()
        ttl = max(0, int(sec.get("gh_cache_minutes") or 30)) * 60
        cached_at, cached_text = self._gh_cache
        if cached_text and _time.time() - cached_at < ttl:
            return cached_text

        token = str(sec.get("github_token") or "")
        mode = random.choice(("new", "active", "trending"))
        pool = await asyncio.to_thread(fetch_github_pool, mode, 20, token)
        if not pool:
            pool = await asyncio.to_thread(fetch_github_html, 20)
        seen = self._gh_seen()
        fresh = [row for row in pool if row["full_name"] not in seen]
        candidates = (fresh or pool)[:10]
        rows = random.sample(candidates, min(5, len(candidates)))
        hg = await asyncio.to_thread(fetch_feed, "https://hellogithub.com/rss", 3)

        lines = [f"🔥 GitHub 近期热门（{datetime.now():%m-%d}）", ""]
        if rows:
            trend, digests = await self._gh_summary(rows)
            if trend:
                lines.append(f"✍️ 趋势：{trend}")
                lines.append("")
            for i, row in enumerate(rows, 1):
                head = f"{i}、{row['full_name']}  ⭐{row['stars']}"
                if row["lang"]:
                    head += f" · {row['lang']}"
                lines.append(head)
                if digests[i - 1]:
                    lines.append(f"   {digests[i - 1]}")
                lines.append(f"   {row['url']}")
        else:
            lines.append("（GitHub 接口没返回数据，稍后再试）")
        if hg:
            lines.append("")
            lines.append("📚 HelloGitHub 最新：")
            for item in hg[:2]:
                lines.append(f"• {item['title']}  {item['link']}")
        text = "\n".join(lines)
        if rows:
            self._gh_cache = (_time.time(), text)
            self._save_gh_seen([row["full_name"] for row in rows])
        return text

    @Command(
        "gh",
        description="GitHub 近期热门项目⌨️",
        pattern=r"^/gh\s*$",
    )
    async def cmd_gh(self, **kwargs: Any) -> tuple[bool, str | None, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        text = await self._gh_text()
        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, text, 1

    @Command(
        "news",
        description="发一条 AI 早报📰",
        pattern=r"^/news\s*$",
    )
    async def cmd_news(self, **kwargs: Any) -> tuple[bool, str | None, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        ok = await self.publish(stream_id)
        if not ok and stream_id:
            await self.ctx.send.text("没抓到新闻或发送失败，看日志", stream_id)
        return ok, "早报已发", 1


def create_plugin() -> MaiBotPlugin:
    return NewsPlugin()
