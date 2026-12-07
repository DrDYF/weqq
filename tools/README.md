# tools

给大脑（DSH）调用的独立脚本，不依赖 MaiBot 也能跑。

| 脚本 | 作用 | 用法 |
|---|---|---|
| `daily_quote.py` | 拉一条毒鸡汤，接口挂了用本地文案兜底 | `python daily_quote.py` / `--json` |
| `restart_desktop_selftest.ps1` | 重启 DSH Desktop 并自测 MaiBot → 桥接 → Agent 全链路 | `powershell -NoProfile -ExecutionPolicy Bypass -File restart_desktop_selftest.ps1` |

## restart_desktop_selftest.ps1

改完桥接插件必须重启 Desktop 才生效，这个脚本把「等 90 秒 → 优雅关 Desktop → 重启 → 等桥接文件刷新 → 自测」串成一条龙，结果写进
`D:\Github Apps\LLBot\_restart_selftest.log`。

自测做的事：

```
1. maibot host open-webui 取一次性登录票据（CLI 要从 MaiBot 目录跑，否则找不到实例）
2. 换 host session → 拿 bot_id
3. 读 /agent 状态，paused 就 resume
4. 投递一句 "reply with the single word pong"
5. 轮询 /agent/events，把 state / error / 前几条事件写进日志
6. 打 RESULT: OK / FAIL
```

只跑自测、不重启：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File restart_desktop_selftest.ps1 -SelfTestOnly
```

## 约定

- 只依赖标准库，能单文件跑
- 强制直连（`ProxyHandler({})`），避免被系统代理劫持
- 有超时、有兜底，失败返回非空结果而不是抛异常给定时任务
- 输出尽量 `--json`，方便上层解析
