# 配置模板

真实值不要进仓库。约定：

```
config/*.example.toml     模板，提交
config/*.local.toml       真值，已 .gitignore
```

## 1. MaiBot 的 Agent 连接（`config/maibot-agent.example.toml`）

粘到 MaiBot 的 `config/bot_config.toml` 的 `[agent]` 段（或按其结构直接改写）：

```toml
[agent]
enabled = true
# 允许指挥 Agent 的私聊用户，格式 platform:user_id
allow_users = ["qq:1000000001"]
# 群聊白名单；群内无法按成员区分，放行整群要谨慎
allow_groups = []

# dsh_desktop = 复用正在运行的 DSH 桌面（无需 API key，推荐）
# dsh         = 起一个 dsh --profile acp 子进程（需 CLI 侧有模型凭据）
connection = "dsh_desktop"
desktop_manifest = ""          # 留空读 ~/.dsh/maibot-desktop.json
acp_command = "dsh"
acp_cwd = "C:/Users/YOUR_NAME/Desktop/UESTC/Agent"
acp_timeout = 120.0
mcp_port = 0                   # 0 = 自动分配回环端口
```

## 2. LLBot 的 OneBot 接入（`config/llbot.example.json`）

LLBot 的实例配置在 `bin/llbot/data/instances/<实例>/settings.json`，端口与令牌也可以用启动参数给：

```
LuckyLillia.exe --ntqq-account 1000000002 --onebot-ws-port 3004 --onebot-ws-token YOUR_ONEBOT_TOKEN
```

要点：

- `--ntqq-account` 必须带上，否则每次都要重新扫码
- token 单独放文件，启动脚本读进变量，不写进 bat 字面量

## 3. MaiBot 适配器指向 OneBot（`config/adapter.example.toml`）

`plugins/maibot-team_snowluma-adapter/config.toml`：

```toml
[connection]
host = "127.0.0.1"
port = 3004
token = "YOUR_ONEBOT_TOKEN"
```

## 4. 需要单独保管的（绝不入库）

| 文件 | 内容 |
|---|---|
| `~/.dsh/maibot-desktop.json` | 桥接端口 + 令牌 |
| `plugins/internetsb_maizone/cookies.json` | QZone 的 skey / p_skey（等于账号控制权） |
| LLBot `qq-session-*.json` | 登录态 |
| MaiBot `data/MaiBot.db`、`data/agent/*` | 聊天记录、记忆、执行记录 |
