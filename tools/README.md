# tools

给大脑（DSH）调用的独立脚本，不依赖 MaiBot 也能跑。

| 脚本 | 作用 | 用法 |
|---|---|---|
| `daily_quote.py` | 拉一条毒鸡汤，接口挂了用本地文案兜底 | `python daily_quote.py` / `--json` |

约定：

- 只依赖标准库，能单文件跑
- 强制直连（`ProxyHandler({})`），避免被系统代理劫持
- 有超时、有兜底，失败返回非空结果而不是抛异常给定时任务
- 输出尽量 `--json`，方便上层解析

后续计划（见 `docs/项目计划.md` P2）：

- `qzone_post.py` —— 发说说 / 读动态（基于 maizone 的 cookie 方式）
- `report_card.py` —— 把若干条内容拼成一张卡片图
