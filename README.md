# weqq

> **我们的 QQ** —— 在 QQ 里说人话就能办事的智能体。

一套「现成组件 + 自研插件」的集成工程：

```
  QQ 客户端 / 群
        │  OneBot 11 (WS)
        ▼
   协议端  LLBot ──────────── 负责和 QQ 说话：收发消息、图片、语音、文件
        │
        ▼
   宿主    MaiBot ──────────── 负责人格、记忆、插件、消息编排
        │  ACP（双向 NDJSON）
        ▼
   大脑    DeepSeek Harness ── 负责理解意图、调用工具、跑长任务
        ▲
        └── MCP（回连工具服务，让大脑能反过来发 QQ 消息）
```


## 目录

| 路径 | 内容 |
|---|---|
| `plugins/` | 自研 MaiBot 插件源码（`dyf_*`），项目的主要资产 |
| `dsh-plugins/` | 跑在 DSH Desktop 里的插件，目前只有桥接 `dsh-maibot-bridge`（含我们的兼容补丁） |
| `tools/` | 给大脑用的独立脚本（每日一言等） |
| `config/` | 脱敏后的配置模板，真实值放本地 `*.local.*`（已忽略） |
| `docs/` | 项目计划、架构说明、踩坑记录 |
| `logs/` | 运行日志（不入库） |

## 上游依赖

**本仓库不含任何上游源码**，只通过公开接口（OneBot / ACP / MCP）对接：

| 组件 | 版本 | 来源 | 备注 |
|---|---|---|---|
| MaiBot | 1.4.9 | https://github.com/Mai-with-u/MaiBot | 许可见其仓库 |
| DeepSeek Harness | 0.2.2-rc.5 | 本机桌面安装 | 提供 ACP 服务端与工具 |
| LLBot (LuckyLilliaBot) | 9.0.10 → 9.0.12 | 厂商发布包 | 原生模块为加固二进制，**不分发** |
| dsh-maibot-bridge | 0.1.1 | https://github.com/SengokuCola/dsh-maibot-bridge | Desktop 侧桥接插件 |

本项目为独立新建仓库，与上述项目无隶属关系。

## 从哪开始读

1. `docs/项目计划.md` —— 分阶段要做什么、验收标准
2. `docs/架构.md` —— 各层职责、消息怎么走、工具清单
3. `docs/踩坑记录.md` —— 已经踩过的坑，复刻必看

## 状态

实验阶段。核心链路（QQ → MaiBot → DSH → 工具 → QQ）已连通，功能按 `docs/项目计划.md` 推进。
