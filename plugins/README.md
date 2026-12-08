# plugins

自研 MaiBot 插件源码。**不是上游代码**，是本项目自己的资产。

| 插件 | 作用 | 依赖 |
|---|---|---|
| `dyf_agent_bridge` | 本机执行桥（pwsh / 发文件 / 派任务给 dsh） | 本机 shell、dsh |
| `dyf_jitang` | `jitang` 工具：群聊取一言、私聊/说说取毒鸡汤，带去重 | 无（两个公开 HTTP API） |
| `dyf_cross_chat` | 跨群代发（`cross_chat_send` 工具 + `@群号 内容` 私聊语法） | OneBot |
| `dyf_forward` | 转发与抑制 | OneBot |
| `dyf_memory` | 长期记忆读写 | 本地 jsonl |
| `dyf_shared.py` | 公共库：解包、分段、权限、投递、日志脱敏 | — |

## 已退役（`_retired/`，代码保留，不再加载）

| 插件 | 原作用 | 为什么退役 |
|---|---|---|
| `dyf_office` | docx / pptx / xlsx 生成与读取（5 个工具） | 通用能力不该各占一个工具位。`run_agent_task` 派给 dsh，它有完整的 office/python 工具链，还能顺带跑脚本、校验结果。 |
| `dyf_media` | 生图 / 改图 / 卡片 / 语音（4 个工具） | 同上。而且它们依赖 ComfyUI(8188)、GPT-SoVITS(9880)，平时根本没起，属于"挂着占位、真用就报错"。 |

判据：**只有必须进 MaiBot 内部（会话、流、表情、记忆库）的能力才做成插件**；
对外部世界做事（写文件、做文档、画图、跑脚本、多步任务）一律走 `run_agent_task`。
插件数封顶在 4~5 个，加新能力不再需要写插件。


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
