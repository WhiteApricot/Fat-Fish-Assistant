# 开发流程

1. 读取[路线图](../ROADMAP.md)与[文档规范](DOCUMENTATION_GUIDELINES.md)。确认当前 main 与任务范围，检查既有工作区修改。阶段性开发使用正式编号。
2. 按 `manifests/` 和 `patches/` 核对锁定依赖与宿主行为。更新补丁时同时审查上游版本、依赖完整性、升级和恢复。接入真实平台使用隔离实例和本地私有配置。
3. 修改运行行为时同步更新对应开发者文档，涉及使用方式时更新用户指南。审查数据范围、权限、重试、错误与兼容。
4. GitHub CI 在 Windows 与 Ubuntu 上使用 Python 3.12 检查语法、发行归档及离线回归。涉及原生适配器的变更还应使用固定 AstrBot 环境运行对应定向回归，需要实机时另行记录。
5. 仅文档变更检查相对链接、描述真实性、私有数据和变更范围。保留短验收结论，详细结果放本地报告。

离线回归在安装清单锁定的 `cryptography` 和 `psutil` 后执行。按终端设置 `PYTHONPATH=src`，运行 `python -m unittest discover -s tests -v`。[CI 工作流](../../.github/workflows/core-tests.yml) · [外部依赖](../DEPENDENCIES.md)

## Windows 日常验收启动

准备好安装依赖、平台接入配置与验收数据后，在当前源码工作区双击 `Start-FFA-Local.cmd`。入口使用源码目录旁的 `Fat-Fish-Assistant.local`，启动其中的 `active/ffa-n01-live/instance` 及 QQ 对应的 SnowLuma。已有的实例数据和凭据由实例自己管理。入口会显示控制台地址，日志位于该实例的 `logs/`。

SnowLuma 启动后，如果 QQ 未接入，请在桌面 QQ 登录测试账号，再在 SnowLuma 控制台选择并注入该进程。默认浏览器为 Chrome 或 Edge 时，入口会在确认本机控制台地址后，自动填入由 Windows 当前用户加密保存的控制台凭据。首次保存或更换口令时，用 `-SaveSnowLumaCredential` 启动 PowerShell 脚本并在安全提示中输入控制台口令。QQ 登录和注入仍由操作员执行。

- 正常停止 FFA 宿主，并保留 SnowLuma 会话。运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\Start-FFA-Local.ps1 -Action stop`。
- 从其他本地根目录启动时，用 `-LocalRoot` 指定部署根。使用显式 Strict 时，先停止宿主，再以 `-Durability strict` 启动。
- 首次部署和正式实例继续使用 [日常运维](../OPERATIONS.md) 的入口。
