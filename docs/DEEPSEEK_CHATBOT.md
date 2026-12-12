# DeepSeek 联网、文件与语音

## 联网搜索与阅读链接

1. 主人或全局管理员用 `/websearch global` 查看全局状态。默认关闭，需要时发送 `/websearch global on`。
2. 在自己的私聊或由群管理员在获准的群中发送 `/websearch on`。用 `/websearch` 确认状态。
3. 试问「请查一下武汉大学公开发布的校历，列出来源」，或发送公开 HTTP(S) 链接并问「这篇文章的主要结论是什么？」。页面需要能被 DeepSeek 访问。
4. 只想关闭当前会话的搜索和链接阅读时，发送 `/websearch off`。

使用 `/websearch sources` 查看当前会话的来源显示，使用 `/websearch sources off` 隐藏网页检索来源，`/websearch sources on` 恢复。这个开关只控制回答中的来源显示，搜索、阅读和记忆的来源校验仍按原规则运行。

## 文件

例如，发两份文档后问「请把两版的时间和费用差异列成表格」。每轮最多 3 份，合计 8 MiB，其中纯文本合计最多 64 KiB。超过限制时请拆分或只发相关章节。

PDF、Word、PowerPoint、Excel、EPUB 和 MOBI 使用 DeepSeek 官方 `deepseek-flash` 解析。纯文本和 HTML 可在获得读取权限后直接解码。文档解析失败时也会尝试文本读取。再次核对原文时可以重发附件。

## 语音

QQ 或飞书发送语音条，肥鱼助手会通过 DeepSeek ASR 转写。单份最多 8 MiB、120 秒。在飞书群里，发完语音后请用同一账号在 90 秒内 @机器人。应用需要能接收普通群消息，详见 [飞书接入](LARK.md)。

## 凭据与费用

联网和转写优先采用当前会话的官方 DeepSeek 凭据，部署时也可配置 `DEEPSEEK_API_KEY`。模型和工具按服务商口径计费。网页可达性受 DeepSeek 服务范围限制，文件解析也受格式和内容质量影响。[DeepSeek 定价](https://api-docs.deepseek.com/quick_start/pricing/) · [文件支持](https://api-docs.deepseek.com/guides/document_parsing/) · [语音转写](https://api-docs.deepseek.com/guides/asr/)

[聊天指令](COMMAND_REFERENCE.md) · [故障排查](TROUBLESHOOTING.md) · [数据与隐私](DATA_AND_PRIVACY.md)
