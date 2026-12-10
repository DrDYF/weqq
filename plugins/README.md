# plugins

自研 MaiBot 插件源码。**不是上游代码**，是本项目自己的资产。

| 插件 | 作用 | 依赖 |
|---|---|---|
| `dyf_agent_bridge` | 本机执行桥（pwsh / 发文件 / 派任务给 dsh） | 本机 shell、dsh |
| `dyf_jitang` | `jitang` 工具 + `/jt`（心灵鸡汤）`/djt`（毒鸡汤）指令；指令把句子注入上下文交给模型说 | 无（两个公开 HTTP API） |
| `dyf_cross_chat` | 跨群代发（`cross_chat_send` 工具 + `@群号 内容` 私聊语法） | OneBot |
| `dyf_forward` | 转发与抑制 | OneBot |
| `dyf_cmd` | 指令中枢：`/help` 列目录、`/groups` 看群名、加载时查指令重名 | — |
| `dyf_media` | 语音回复（`send_service.before_send` 把出站文字换成语音）+ 文生图 + 以图生图 | GPT-SoVITS(9880)、ComfyUI(8188)、SiliconFlow |
| `dyf_memory` | 长期记忆读写 | 本地 jsonl |
| `dyf_leave` | 早自习考勤：`/考勤` 播报到目标群；群里说「张三请假 / 张三不在」登记；同学说「我请假」只记本人，支持「明天/后天」 | 本地 jsonl + 名单 JSON |
| `dyf_answer` | 答案库：`/存答案` 录入并生成 md，同学问起自动发文件；私有库只主人可见，7 天自动清理 | SiliconFlow 无关，本地文件 |
| `dyf_shared.py` | 公共库：解包、分段、权限、投递、日志脱敏 | — |

## 已退役（`_retired/`，代码保留，不再加载）

| 插件 | 原作用 | 为什么退役 |
|---|---|---|
| `dyf_office` | docx / pptx / xlsx 生成与读取（5 个工具） | 通用能力不该各占一个工具位。`run_agent_task` 派给 dsh，它有完整的 office/python 工具链，还能顺带跑脚本、校验结果。 |

### dyf_media 退役又恢复（2026-12-08）

12-07 曾把它整个退役，理由是"生图、卡片都该走 dsh"。这个判断对生图成立，对语音不成立：

**语音不是"对外部世界做事"，而是改自己的出站消息。** 它挂在 `send_service.before_send` 上，
返回 `modified_kwargs` 把文字换成 `record` 段，`run_agent_task` 是另一个进程，够不到这条链路，
派 dsh 也发不出语音。所以语音必须留在插件层。

恢复时顺带删掉了 `make_diagram`（HTML/SVG 截图）和 `make_card`（文字卡片）两个工具：
实际没人用，而且都能用 dsh 的 `run_agent_task` 顶掉。插件现在只剩语音、生图、以图生图。

判据：**必须改 MaiBot 内部数据流（会话、流、出站消息、表情、记忆库）的能力做插件**；
对外部世界做事（写文件、做文档、画图、跑脚本、多步任务）一律走 `run_agent_task`。


## 部署

每个插件目录里的 `config.example.toml` 是模板，真实值不要提交：

```
cp plugins/dyf_media/config.example.toml <MaiBot>/plugins/dyf_media/config.toml
# 然后填自己的 QQ 号、路径、API key
```

插件的四件套要求（缺一样就不加载）：

```
_manifest.json     manifest_version=2 / id / i18n / plugin_type，不能有 entry 字段
config.toml        [plugin] + config_version
plugin.py          末尾 def create_plugin()
类里                async def on_config_update(self, scope, config_data, version)
```

## 注意

- 改插件前先停 MaiBot：热重载会抓到写了一半的文件，之后整个插件可能不再加载。
- `@Tool` 里做权限判断用 `kwargs["user_id"]`，别按昵称反查（见 `docs/踩坑记录.md` 第 5 条）。
- 发文件要先 `ctx.files.upload()` 拿 ref 再 `send()`，直接传路径不认。
