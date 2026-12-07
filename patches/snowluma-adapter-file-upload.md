# 让 OneBot 标准画像用独立上传动作发文件

**目标文件**：`<MaiBot>/plugins/maibot-team_snowluma-adapter/profile.py`

## 症状

生成好的 docx 发不出去，MaiBot 日志：

```
[SendService] 发送file消息到 <session>
Platform IO 发送失败: platform=qq driver=gateway:... status=DeliveryStatus.FAILED
error=OneBot v11 标准模式不支持消息段: file
```

## 根因

适配器按"客户端画像"决定文件怎么发。LLBot 的 `get_version_info` 不报 NapCat / SnowLuma，
被判成 `onebot_v11` 标准画像，该画像 `split_file_upload=False`，于是把 `file` 段塞进
`send_private_msg` —— 标准 OneBot v11 没有这个段。LLBot 实际实现了
`upload_private_file` / `upload_group_file`（见其 `onebot-actions.json`）。

## 改法

```python
ONEBOT_V11_PROFILE = ClientProfile(
    client_type="onebot_v11",
    expected_app_name="",
    msg_action_style=MSG_ACTION_STYLE_TARGETED,
    split_file_upload=True,      # ← 只改这一行（原值 False）
    ...
)
```

## 验证

让机器人发一个文件，日志里应出现：

```
[文件] love_letter.docx，大小: 39504，类型: application/octet-stream，file_ref: ...
```

有 `file_ref` 就是上传成功；再确认手机端收到文件。
