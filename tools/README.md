# tools

给大脑（DSH）调用的独立脚本，不依赖 MaiBot 也能跑。

| 脚本 | 作用 | 用法 |
|---|---|---|
| `daily_quote.py` | 拉一条毒鸡汤，接口挂了用本地文案兜底（已被 `dyf_jitang` 取代，留作独立脚本） | `python daily_quote.py` / `--json` |
| `check_regress.py` | 扫当天 MaiBot 日志，核对回归清单里那几条台词跑过没有 | `python tools/check_regress.py` |
| `soak.ps1` | 24 小时挂机观察：端口、内存、错误数、会话数，写 CSV | `powershell -File tools/soak.ps1 -Minutes 1440` |

约定：

- 只依赖标准库，能单文件跑
- 强制直连（`ProxyHandler({})`），避免被系统代理劫持
- 有超时、有兜底，失败返回非空结果而不是抛异常给定时任务
- 输出尽量 `--json`，方便上层解析

说明：回归和挂机脚本不是"给大脑调用"的，是给人排查用的，放在同一个目录图方便。
