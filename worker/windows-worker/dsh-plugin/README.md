# Worker DeepSeek Harness 桌面桥

此插件将受管 Worker 任务投递到 DeepSeek Harness 的指定工作区。本机 Worker 与桌面进程通过仅监听回环的独立入口交换首轮状态。会话显示在该工作区，用户可以从原应用继续对话。

## 配置工作区和预设

桌面配置为 `port` 和 `workspaces`，每个授权工作区登记 `path`、`workspaceId`、`preset`、`presetSha256`、`restrictedPresetVerified`。`presetSha256` 是 DSH 通过预设文档 `readDocument` 返回的 `content` 字符串的 UTF-8 SHA-256。只在通过该版本的受限工具和工作区验证后，将 `restrictedPresetVerified` 设为 `true`。

## 让两个进程读取同一份令牌

日常启动可使用同一份本机令牌文件。将插件的 `tokenFile` 与 Worker 的 `engines.dsh.desktop.token_file` 都设为这个文件的本地绝对路径。用密码学随机数生成单行 URL 安全令牌，例如 Python `secrets.token_urlsafe(32)`，并用 Windows ACL 将文件读取权限限制至当前用户。配置只填写路径。令牌变更后，等当前任务结束并重启 DSH App。未设置路径时，双方可继续从进程环境变量 `FFA_WORK_DSH_DESKTOP_TOKEN` 获取令牌。

## 设置工具和编辑范围

使用独立的 `@deepseek-ai/dsh-agent-preset`。在此预设的 `plugins` 中加载本包的 `ffa-work-desktop/restricted`（直接加载时用 `restricted.mjs` 的绝对文件 URI）和 `@deepseek-ai/dsh-tool-executor-native`。前者移除继承的工具，后者选用原生工具呈现。使用文件 URI 时，从同一目录加载 `server.mjs` 与 `restricted.mjs`。

经本机授权的工作区可在桌面桥的 `workspaces` 登记中设置 `allowEdit: true`，再按 Worker 的隔离编辑配置登记该工作区和可写文件。运行 `/work edit dsh --app <工作区> <任务>` 时，首轮出现在登记工作区的原生会话。文件工具通过 Worker 访问隔离副本，并遵守工作区原有的文件范围和审批模式。首轮结束后，Worker 收回文件操作授权和凭据，然后生成可核验的补丁。在 DSH 内接续同一会话时，可查阅首轮已核验的文件内容。需要实际修改文件时，通过新的 Worker 编辑任务发起。

## 检查首轮、续聊和取消

在独立的 DeepSeek Harness 验收环境安装本插件，配置工作区及其受限预设，重启后用 Worker 启动一次测试任务。会话应从对应工作区打开并在同一会话中手动发送第二条消息。首轮取消必须等到宿主报告空闲。若宿主报告无法确认，就在任务记录处理待核对状态。

桌面桥跟踪任务结果与取消。桥接返回提问或审批请求后，Worker 将其交回肥鱼助手，在发起任务的会话中等待回复。超时或权限失效时不再继续操作。首轮成功后，可以在桌面会话中继续对话。官方 Computer Use 桌面任务需要将专用空工作区的 `allowCua` 设为 `true`，并使用已核验的受限预设。Worker 在本轮提供临时 MCP 地址和凭据，桌面桥只挂载官方的 `cua_get_api_reference`、`cua_run_code` 和 `cua_reset`。应用授权和键鼠操作仍由官方服务通过 Worker 请求确认。桌面任务不能同时请求隔离编辑或调用项目文件工具。结束或取消后，桌面会话保留，控制权限收回。

## 升级

升级插件前先等待现有任务结束，保留原工作区与令牌配置。将插件目录更新到同一发行包中的版本，再重新加载原桌面应用。固定路径失效时，Worker 会尝试 Windows 的应用路径登记。程序或 app.asar 内容变化后，仍需核实新版本并更新本机登记。
