# 用肥鱼助手预览小红书图文笔记

在**主人已认证的私聊**中，附上 1 至 3 张静态图片，发送下面这条多行消息。也可引用自己发送过且可核验的图片。

```text
/xhs publish draft 周末散步
这次沿着湖边走了两公里。
```

肥鱼助手将按顺序回送图片、标题、正文、话题、声明、账号和可见范围。首图为封面，默认仅自己可见。图片会经过格式和大小检查，必要时转换成 PNG 并缩小。以预览图为准。

| 需求 | 指令示例 |
|---|---|
| 改标题或正文 | `/xhs publish edit title 湖边散步`、`/xhs publish edit body 沿湖两公里。` |
| 让模型改稿 | `/xhs publish edit rewrite 精简成一句话`。可在 rewrite 后加 `from 公开笔记ID` 并接改稿要求，只以已核验的公开材料检索相关阅读 |
| 调换两张图片、替换整组图片 | `/xhs publish images 2 1`，或附图发送 `/xhs publish images` |
| 设置话题 | `/xhs publish edit topics 散步 湖边`。省略话题名清空 |
| 调整可见范围 | `/xhs publish edit visibility private` 或 `/xhs publish edit visibility public` |
| 逐项核对原创和 AI 声明 | `/xhs publish edit original on`、`/xhs publish edit ai on`。仅在相应声明确实不适用时可将 on 改成 off |
| 用 Word 改正文 | `/xhs publish word`，编辑指定正文区域后附文件发送 `/xhs publish import`。需要当前会话支持文件 |
| 重新预览、取消 | `/xhs publish preview`、`/xhs cancel` |
| 检查进度、重新核对本人作品 | `/xhs publish status`、`/xhs publish reconcile` |

**只有实际支持的接口与参数才能提交。** 当前创作接口缺少原创与 AI 声明选项，勾选任一声明时仅提供预览。草稿默认开启 AI 声明，模型改稿也会开启。需要声明时请保留它并通过平台官方入口发布。未能唯一核实话题时也会停止提交。

完整预览送达后，在同一私聊 **90 秒内**发送 `/xhs confirm`。每次改稿都需要检查新版。确认超时或重启后请重新预览，图片最多保存 24 小时。取消只能终止尚未派发的草稿。

若提示结果未知，使用对账指令，避免重复发帖。本人可见不能证明他人可见。若作品列表缺少审核、图片顺序或可见性证据，可能一直无法结算，当前会话和账号的新草稿也会暂停。
