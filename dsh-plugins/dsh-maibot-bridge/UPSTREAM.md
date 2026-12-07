# 上游与我们的改动

## 来源

```
仓库    https://github.com/SengokuCola/dsh-maibot-bridge
版本    v0.1.1（tag v0.1.1）
基线    6f01f7c  docs: 更新公开仓库安装说明
许可    MIT (c) 2026 SengokuCola
```

本目录是 **v0.1.1 的源码副本 + 我们的兼容补丁**，不是子模块，也不是 fork 仓库。
保留 LICENSE 与原作者署名，改动全部记录在下面。

## 我们的改动

### 1. 兼容 DSH 0.2.2：模型选择接口搬家

`desktop-acp.js` 原来两处调用：

```js
ctx.sessionController.agents.selectionFor(record.agent).current
```

DSH 升到 0.2.2-rc.5 后 `agents.selectionFor` 不存在了，报
`ACP: {"code":-32603,"message":"Internal error: ctx.sessionController.agents.selectionFor is not a function"}`。

新接口在 `agentDefaultModel` 服务上（`currentSelection()` 返回 `{provider, model, reasoningEffort?}`）。
改法：加一个兼容函数，优先用新接口，取不到再回退旧接口 —— 这样老版本 DSH 也不会坏。

```js
function currentSelection(record) {
  try {
    if (ctx.agentDefaultModel && typeof ctx.agentDefaultModel.currentSelection === 'function') {
      return ctx.agentDefaultModel.currentSelection()
    }
  } catch (error) { void error }
  return ctx.sessionController.agents.selectionFor(record.agent).current
}
```

## 我们依赖的 DSH 内部接口

这些不是公开协议，DSH 每次升级都可能变，升级前先跑一遍自测：

| 接口 | 用途 | 0.2.2-rc.5 状态 |
|---|---|---|
| `sessionController.create({cwd})` | 新建会话 | 在 |
| `sessionController.modelCatalog()` | 列模型 | 在 |
| `sessionController.selectModel(...)` | 切模型 | 在 |
| `agentDefaultModel.currentSelection()` | 读当前模型 | 在（本次新增依赖） |
| ~~`sessionController.agents.selectionFor()`~~ | 读当前模型（旧） | **已移除** |

## 自测

```powershell
cd weqq\dsh-plugins\dsh-maibot-bridge
node --test test/session.test.js test/transport.test.js
```

6 个测试全过即视为补丁没破坏原有行为（测试只覆盖会话/传输层，不覆盖上面的模型选择调用）。

## 更新上游时

```powershell
# 1. 拉一份干净的上游到临时目录（注意：本机 git 配了代理，FlClash 不在时要禁掉）
git -c http.proxy= -c https.proxy= clone https://github.com/SengokuCola/dsh-maibot-bridge.git /tmp/mb-bridge-new

# 2. 对比差异，重点看 desktop-acp.js 与 test/
git -C /tmp/mb-bridge-new log --oneline 6f01f7c..HEAD
git -C /tmp/mb-bridge-new diff 6f01f7c -- desktop-acp.js

# 3. 确认新版本是否已自带 DSH 兼容修复；如果上游修了同一处，丢掉我们的补丁、走上游实现

# 4. 覆盖源码前先跑测试，再更新本文件里的「基线 commit」
```

**别直接覆盖**：本目录的文件可能带着我们的补丁，覆盖前先 `git diff` 看一眼。
