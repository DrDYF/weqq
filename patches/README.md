# patches

第三方插件的本地补丁。这些不是我们的代码，是别人仓库里的文件；
升级插件后必须重打，否则功能会静默回退。

每个补丁文件里写了：症状、根因、改哪一行、怎么验证。

| 目标 | 文件 | 为什么 |
|---|---|---|
| `maibot-team_snowluma-adapter` | `snowluma-adapter-file-upload.md` | LLBot 标准模式不认内联 file 段 |
| `github_FleetingEternity-qyt_qq-like` | `qq-like-zanwo.md` | 加 `/赞我`（缺省点自己）＋回话固定成 👍成功 / 禁止白嫖 |
