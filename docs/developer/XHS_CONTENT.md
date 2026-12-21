# 小红书内容接入

[用户指令](../commands/XHS.md) · [可选环境](XHS_RUNTIME.md) · [图文发布](XHS_PUBLICATION.md) · [可信互动](XHS_INTERACTION.md) · [探索与推荐](XHS_EXPLORATION.md) · [阅读记忆](LIVING_MEMORY_RUNTIME.md)

## 运行边界

- `PlatformGateway` 注册 `/xhs`，`gateway/xhs_commands.py` 校验主人私聊和当前主体。自然语言工具不暴露小红书写命令。管理请求通过 `desktop_xhs.py` 校验有限设置，再走同一调度。应用侧账号凭据只保存在实例私有目录。
- `external_platform/xhs_client.py` 负责工作进程和请求串行化。子进程用固定解释器、隔离模式、受限环境和标准输入输出。仅允许 `xhs_worker.py` 中列出的调用。SDK 请求尝试次数为一次，禁止通过重试补发不确定写入。SDK 临时缓存按调用回收。
- `xhs_auth.py` 分开处理创建、扫码、建立会话和服务端身份复核。默认 HTTP 客户端自报产品与实际系统，去除上游默认 macOS 浏览器标识。扫码同意不代表已登录。初次绑定建议部署时指定 `FFA_XHS_BOT_ID`。换号必须先清除旧登录态并核对配置。
- 平台验证、会话失效和 IP 限制会暂停后台动作。操作员处理后通过 `/xhs account verify` 核实。登录凭据、挑战码、签名链接和原始响应不得进入诊断报告或模型。日志只记录异常类型。真实手机确认后完成接口返回 -1、账号仍为游客的场景已加入拒绝保存的回归测试。
- 纯 HTTP 登录是[上游客户端的候选路径](https://github.com/kyalpha313/xhs-cli-headless/tree/ffb70f4a9a5a137ef70b7cf14b770b75bb3d8589)。[官方授权范围](https://openaccount.xiaohongshu.com/docs/scope)中的基础资料权限不能用来证明普通个人号有笔记读写权限。未引入浏览器或桌面远控作为降级方式。

## 证据处理

`xhs_notes.py` 逐跳限定 HTTPS 域名与路径，仅接受唯一的笔记原生 ID。独立无登录请求只解析结构化数据，不执行页面代码。登录读取的作者、标题和正文与公开快照一致时才允许公开使用。图片模型只读取单独取得的公开图序。分享参数保存在账号范围内，公开引用只使用规范地址。

`gateway/xhs_read.py` 对公开笔记按需取图、召回历史和生成摘要。保存的当前阅读记录使用独立原文节选，避免将模型的历史联想写成新证据。联想依赖已启用的内容卡和授权，不强制建立联系。检索以本地可见的授权、期限、版本和来源为准，不能实时感知平台尚未同步的转私密。

## 验证

使用 CPython 3.12、项目测试依赖与 `PYTHONPATH=src` 运行 `python -m unittest discover -s tests -p "test_xhs*.py"`，另运行 `test_desktop_xhs`、`test_reading_recall`、`test_command_matrix` 和管理备份恢复用例。单独运行测试模块时将 tests 目录加入导入路径。不要把真实账号文件放进夹具。

当前阻塞项包括个人号的稳定会话、真实多图和通知字段、独立公开核验、官方 AI 的结构化提及、创作声明和长时资源验收。自动外发默认关闭。真实账号未通过身份检查时不得登记为已完成平台交付。
