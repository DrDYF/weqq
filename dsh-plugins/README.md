# dsh-plugins

跑在 **DSH Desktop** 里的插件（不是 MaiBot 插件）。和 `plugins/` 目录（MaiBot 侧）分开，因为它们的加载方式、更新方式、故障表现完全不同。

| 目录 | 作用 | 上游 |
|---|---|---|
| `dsh-maibot-bridge/` | 让 MaiBot 通过 ACP 连上正在运行的 DSH Desktop | [SengokuCola/dsh-maibot-bridge](https://github.com/SengokuCola/dsh-maibot-bridge) v0.1.1 (MIT)，含我们的兼容补丁 |

## 装法

Desktop profile 用 `link:` 指向本目录，改这里即改实际加载的代码：

```powershell
dsh plugin --profile desktop add link:C:\Users\YOUR_NAME\Desktop\UESTC\weqq\dsh-plugins\dsh-maibot-bridge
```

改完要**重启 Desktop** 才加载（DSH 不热更 node_modules），重启后会在 `~/.dsh/maibot-desktop.json` 写新的端口与令牌。

## 注意

- 这类插件依赖 DSH 的内部服务名，跨 rc 版本随时会断。每个插件的 `UPSTREAM.md` 里都列了「我们依赖的接口」，DSH 升级前先跑自测。
- 桥接文件（端口 + 令牌）属于凭据，别提交、别外发。
