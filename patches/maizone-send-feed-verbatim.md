# 让 maizone 的 send_feed 支持原文照发

**目标文件**：`<MaiBot>/plugins/internetsb_maizone/plugin.py`

## 症状

让它「发条说说，配句鸡汤」，说说发出去了，但内容是模型**重写**过的：
给的主题是《三体》「碑是那么小，与其说是为了纪念，更像是为了忘却」，
发出来变成「碑那么小，与其说是纪念，更像是为了忘却呀 趁还记得，就多记一会儿吧」。

## 根因

`send_feed` 工具只收 `topic`，内部走 `send_feed(topic)` → 让模型按主题重新写一条。
插件里其实有 `send_feed_api(message=...)`，走 `publish_emotion(content=message)`，
是原文发布，但没暴露给工具。

## 改法

给工具加一个可选参数 `content`，填了就直接原文发布：

```python
ToolParameterInfo(name="content", param_type=ToolParamType.STRING,
                  description="要原样发布的正文；填了它就不再生成，直接发", required=False)
...
verbatim = (content or "").strip()
if verbatim:
    result = await self.send_feed_api(message=verbatim)
    ok = bool(result.get("result"))
    return ok, str(result.get("message") or ""), 1
success, message = await send_feed(topic)
return success, message, 1
```

## 验证

说「发条说说，正文用这句：xxx」，空间里应出现一模一样的 `xxx`（不增删字）。
