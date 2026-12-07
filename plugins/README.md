# plugins

自研 MaiBot 插件源码。**不是上游代码**，是本项目自己的资产。

| 插件 | 作用 | 依赖 |
|---|---|---|
| `dyf_media` | 生图 / 改图 / 卡片 / 语音 | ComfyUI(8188)、GPT-SoVITS(9880)、SiliconFlow |
| `dyf_office` | docx / pptx / xlsx 生成与读取 | python-docx、python-pptx、openpyxl |
| `dyf_memory` | 长期记忆读写 | 本地 jsonl |
| `dyf_cross_chat` | 跨群代发（支持 `+30s` / `@明天 08:30` 等语法） | OneBot |
| `dyf_forward` | 转发与抑制 | OneBot |
| `dyf_agent_bridge` | 本机执行桥（pwsh / 发文件 / 派任务） | 本机 shell |
| `dyf_shared.py` | 公共库：解包、分段、权限、投递、日志脱敏 | — |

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
