# qq-like 插件：/赞我 + 固定回话

**目标文件**：`<MaiBot>/plugins/github_FleetingEternity-qyt_qq-like/plugin.py`
**上游**：FleetingEternity/qyt_qq-like（第三方，升级会覆盖）

## 症状

1. 只发 `/赞` 不指定目标时报「请通过 @、回复消息或 QQ 号明确指定一个目标」——
   想给自己点赞还得 @ 自己一次。
2. 回话是一长串带括号的原文，群里刷屏；只有主人自己看，不需要那么详细。

## 改动（三处）

```python
# 1. 触发词加「赞我」（两处：模块常量和 _parse_message 里的严格校验）
COMMAND_PATTERN = r"/(?:点赞|赞我|赞|zan)(?=\s|$)"

# 2. 没指定目标就点发命令的人自己
if not targets:
    if replies and ...:  targets = set(replies)
    else:
        sender_id = self._sender_id_from_message(message)
        targets = {sender_id}

# 3. 回话固定短句，真因只写日志
if not ok:
    self.ctx.logger.info("[qq_like] 失败原因：%s", reply)
if ok:
    reply = "👍成功"
elif any(key in str(reply) for key in ("权限", "隐私", "privacy")):
    reply = "他不让赞"      # 腾讯回「由于对方权限设置，点赞失败」
else:
    reply = "禁止白嫖"      # 额度用完 / 冷却 / 适配器没回执
```

## 验证

- 群里发 `/赞我` → 回「👍成功」；对方名片设了隐私限制 → 「他不让赞」；额度/冷却 → 「禁止白嫖」
- 发 `/赞 @某人 5` → 照旧，点对方 5 个
- 失败时的真实原因在 `logs/app_*.log.jsonl` 里搜 `[qq_like] 失败原因`

## 注意

- 这是第三方插件，**升级必被覆盖**，升级后按上面三处重打。
- 原始文件备份在同目录 `plugin.py.bak-before-zanwo`。
- 顺带把 `/help` 里的插件来源后缀关了（`dyf_cmd` 的 `[help].show_plugin = false`），
  这条是我们自己的配置，不算补丁。
