# 用肥鱼助手操作自己的 Windows 电脑

想在手机上拿到电脑里的一份文件，先让这台电脑运行 **Windows Worker**。它负责找文件和执行任务。你仍在 QQ 或飞书里向肥鱼助手发消息，不用为 Worker 再登录聊天账号。

已配对的用户可以直接看[电脑指令和权限表](commands/WORK.md)。第一次使用请先完成下面的安装和配对。当前版本要求肥鱼助手与 Worker 在同一台 Windows 电脑上，用同一个 Windows 用户完成配对。

## 同机配置

### 安装程序

准备 64 位 Python 3.12，解压 Worker 离线包。在解压目录打开 PowerShell，执行下面的命令。如果有多个 Python，请把 `python` 换成对应的解释器完整路径。

```powershell
.\Install-Worker.ps1 -Python python
```

默认安装在当前用户的 `%LOCALAPPDATA%\FatFishWorker`。下文沿用这个位置。安装包中的 `config.example.json` 用来查阅可选设置，实际配置由配对步骤生成。

### 配对并检查连接

在肥鱼助手源码根目录打开 PowerShell。把前两行改成自己的实例目录和肥鱼助手使用的 Python 路径。实例目录里应有 `instance.json` 和 `private`。下列各行在同一个窗口中执行。

```powershell
$instance = 'D:\Fish\instance'
$python = 'D:\Fish\venv\Scripts\python.exe'
$homeDir = Join-Path $env:LOCALAPPDATA 'FatFishWorker'
$invite = Join-Path $homeDir 'setup.work-invite'
& $python .\fat_fish_management\setup_work.py --instance $instance --invite $invite
& "$homeDir\Worker.ps1" --config "$homeDir\config.json" --pair $invite
```

邀请十分钟内有效，只能用一次，导入前请让它留在原位置。看到「已导入配对邀请」后，启动肥鱼助手。若之前已经在运行，先重启一次，让它读入新配置。

```powershell
& "$homeDir\Start-Worker.ps1" -Config "$homeDir\config.json" -State "$homeDir\state"
```

用主人账号在私聊发 `/work status`。看到桌面和磁盘状态就可以接着设置了。启动命令返回只说明本机程序已启动，连接状态以聊天回执或桌面健康检查为准。

### 先试一个文件

1. 在电脑上准备 `C:\Work\WorkerDemo`，放一份 `report.txt`。
2. 打开配对生成的 `config.json`。在 `roots` 中添加 `"project": "C:\\Work\\WorkerDemo"`。如果没有 `roots`，可参照[配置样例](../worker/windows-worker/config.example.json)添加，保留原有配对字段。
3. 重启 Worker，私聊发 `/work get project report.txt`。你也可以说「把 project 目录里的 report.txt 发给我」。只想查名字时用 `/work find project report`。

## 从 DeepSeek Harness 启动

安装[桌面设置插件](../examples/dsh/ffa-bilibili-settings/README.md)后，在「设置 → 聊天 → Work APP」查看设备状态。要让设置页找到上面的安装位置，为**启动肥鱼助手的进程**设置下面两个变量。第一项指向包含 `config.json` 和 `state` 的目录，第二项指向包含 `Worker.ps1` 的程序目录。分开安装时分别填写。

```powershell
$homeDir = Join-Path $env:LOCALAPPDATA 'FatFishWorker'
[Environment]::SetEnvironmentVariable('FFA_WORK_APP_HOME', $homeDir, 'User')
[Environment]::SetEnvironmentVariable('FFA_WORK_APP_PROGRAM', $homeDir, 'User')
```

设置后完整退出再打开桌面应用和肥鱼助手，让新进程读取这两个变量。如果桌面由其他常驻程序启动，也要让启动程序读到新设置。

- **启动本机 Work APP** 在后台运行。等待健康检查显示已连接，启动时不需要保留命令窗口。
- **重启后台** 适合修改本机配置后使用。**关闭后台** 只停 Worker，肥鱼助手仍能聊天。正在处理任务或等待你确认时，先完成或取消任务。
- **彩蛋总开关** 和各分项与主人私聊设置同步。总开关关闭后保留分项偏好，已开始的效果继续播放。爱心、烟花共用「动画」。从旧版升级时，只要一项曾经关闭，整组就保持关闭，直到你重新开启。

## 常用操作

### 记住项目和登记脚本有什么区别

| 你的回复 | 电脑会记住什么 | 以后如何使用 |
| --- | --- | --- |
| 在两个同名项目中回复 `2 记住` | 项目名对应第二个目录 | 下次说项目名时，优先找这个目录 |
| 唯一候选时发 `/confirm` | 只同意当前请求 | 下次运行未登记脚本仍需确认 |
| 提示允许时回复「同意 登记脚本」 | 这次选定脚本的运行版本 | 再次准确命中该版本时可以直接运行。文件或运行环境改变后重新核对 |

例如，用 `/work project remember "D:\课程" Python学习` 给目录起名。下次直接说「把 Python学习 项目里第九课的 Python 原文件发给我」，或者「运行 Python学习 里昨天改过的训练脚本」。多份候选请引用问题回复编号。`/work project list` 可以查看别名，`/work project forget Python学习` 只移除聊天登记的别名，原文件仍在。

记住目录后，脚本和文件检索可以使用同一项目名。已配置的 DSH、Codex 也能直接用它作为只读任务的工作目录。例如发送 `/work agent dsh background Python学习 总结这个项目的课程内容`。编辑原件仍需单独配置。DSH 应用会话需要桌面桥授权，后台任务无需打开应用。

### 只记得内容或大概位置

只记得上级目录时，可在本机的 `project_search.roots` 中加入希望检索的资料目录。也可以先把常用目录记为项目。随后在私聊说「帮我找研究生课程里讲共享单车的演示文稿」或「把昨天的实验日志发给我」。用 `/work project find - --location 研究生 --type pptx 共享单车` 可以给出相同线索。短横线表示从允许搜索的目录中查找。目录提示采用路径片段匹配，写几个有把握的词即可。

助手先查文件名和路径，再查文本、代码、日志、DOCX、PPTX、XLSX 和文字版 PDF。大日志优先看开头和末尾。扫描件、加密文档和旧版二进制 Office 文件无法直接检索正文。日期按电脑上的修改时间判断，不能单凭日期认定实验已经完成。

需要进一步判断时，可在本机启用 `project_search.semantic_search`（默认关闭），配置好 DSH 和模型密钥并重启 Worker。找不到明确结果时，DSH Flash 会关闭思考，查看目录、尝试其他关键词、阅读候选摘要，必要时发回问题。检索描述、相对路径、文件名和部分正文会发给模型服务。只把适合分享的目录纳入搜索范围。

### 收发文件和截图

- QQ 私聊中，引用自己发送的文件并发 `/work save inbox`。无法引用时，若 90 秒内在这个私聊只发过一份可用文件，可发 `/work save inbox recent`。要替换同名文件用 `/work overwrite inbox recent`，核对文件名和路径后再确认。普通保存会保留编号副本。目标有变化、被占用或磁盘不支持安全替换时，覆盖会停止。
- 在助手回复之前补发关联的保存命令，助手只处理文件操作。只发文件时仍可正常聊天。后续对话可参考回执、文件名以及核验过的短文本内容。
- 主人用 `/work screenshot primary` 截主屏，或说「请截主屏，告诉我前台窗口在做什么」。截图由对话模型直接解读，系统回执不附带识别文字。成功提示和图片分开发送。
- 主人私聊可用 `/work screenshot window:Typora` 截取已打开的应用，不必预先登记。`/work screenshot "Visual Studio Code" describe` 还会识别所选窗口中的文字。优先按程序名查找，其次按窗口标题匹配。若需选择，请在五分钟内引用提问回复序号。窗口过多时可改用更完整的标题。定位失败时不会改截主屏。
- 分享前，主人要在 `windows` 里登记窗口标题、程序位置、`share_safe` 和 `share_region`。区域按窗口内的像素坐标填写。全局管理员私聊和可信 QQ 群的成员可用 `/work screenshot shared`，只会收到登记区域。群里所有人都看得见这张图。授权方式见[账号与群管理](commands/ACCOUNT.md)。

取到文件后，可以在同一段聊天里追问“刚才那份文档讲了什么”。助手会参考已发送文件的开头片段，最多 600 个字符。支持常见文本、代码、Word、Excel、PowerPoint 和带文字的 PDF。扫描件、加密文档或含敏感信息的片段可能只有文件名可用。

### 让 DSH 或 Codex 接手

Windows 后台任务使用 Codex 的非提权沙箱，无需在电脑前批准安装管理员组件。这个设置只作用于助手启动的进程。只读任务仍不能改文件，编辑任务只在隔离副本里工作。非提权模式的网络隔离能力较弱，不支持单独禁止读取指定路径。

先用 `/work models dsh` 或 `/work models codex` 查看本机支持的选项。默认使用原生应用会话。DSH 默认 DeepSeek V4.1 Flash、高思考强度，Codex 默认 GPT-6.2 Sol、中思考强度。可在工作区名前加 `--model`、`--effort`。

| 目标 | 在主人私聊中发送 |
| --- | --- |
| 在应用里保留会话 | `/work agent codex app project 检查测试失败的原因` |
| 单独在后台执行 | `/work agent dsh background project 总结已登记的文档` |
| 接着上一次做 | 引用最初指令说明继续做什么，或发送 `/work agent codex --continue 12ab34cd project 解释第二项错误` |
| 另起一条会话 | `/work agent codex --new project 阅读项目说明` |
| 新会话沿用之前的结论 | 「让 Codex 在 project 新开一个会话，参考任务 12ab34cd 的结果，整理待办」。请换成原任务的短号，重号时用完整编号 |

主人在私聊中引用只读应用任务的成功回执，发送「继续这个任务，……」即可在原工作区接续。引用提问时直接回答，收到审批时核对动作再批准。引擎问题和最终状态会引用发起任务的消息。日常模式下，普通自然语言任务由人格直接回复成功或失败原因，不再重复发送处理中和结束通知。提问、审批及需核对的关键结果保留系统原文。人格生成失败时用系统回执兜底。斜杠命令保留系统回执。Agent 公开回复正文不超过 1500 字时直接发送「【系统】Agent回复：」和原文，附带可用的模型与思考强度。超过 1500 字时发送 `agent-reply.md`。自然语言任务另有人格总结。主动用 `/work fetch` 仍可领取原文件，编辑任务有补丁时优先领取补丁。

桌面应用可以保持打开。有时 Codex 应用仍在占用旧会话，关闭标签页后也可能如此。Worker 会短暂等待。如果提示旧会话被占用，本轮尚未开始。可以等原任务结束，再在原私聊引用只读接续的失败回执回复「再试一次」，每条失败回执可重试一次。着急拿到结果时，可以新开会话引用之前的摘要。这样会创建一条独立记录。

### 改代码和操作窗口

`/work edit dsh project 修正说明文件标题` 默认在应用会话里处理。用 `--background` 选择独立后台任务，`--app` 明确使用应用。两种模式都从已提交的代码创建单独副本。默认审核模式下，DSH 修改副本可能需要批准，向原项目应用改动还要单独确认。补丁（.patch）只记录文件修改前后的差异，收到补丁不会自动改动原件。用 `/work fetch 任务号` 领取补丁，`/work apply 任务号` 查看预览。完整模式会自动应用通过核对的修改，原项目需要保持同一提交、没有未提交改动。

操作登记窗口用 `/work computer project editor 填写测试表单`。默认逐步确认。主人可在本机对指定窗口配置完全模式，再用 `/work computer --full project editor 填写测试表单` 直接执行。当前桌面必须解锁。后台或最小化的窗口只要仍提供可操作的控件就能处理。若应用隐藏了控件，先恢复窗口。应用自己打开的对话框可能改变焦点。

需要配置引擎、程序校验、编辑权限或代理时，参阅 [Worker 配置](../worker/windows-worker/README.md)和 [DSH 桌面桥](../worker/windows-worker/dsh-plugin/README.md)。

### 彩蛋与选择回传

主人使用 `/work effects animation off` 暂停动画，用 `/work effects animation on` 恢复。旧版 `hearts` 和 `fireworks` 开关都会控制整组。播放时仍分别用 `/work effect hearts` 和 `/work effect fireworks`。

- `/work effect popup --text "现在开始吗？" --button "开始" --button "稍后" --width 440 --height 240 --position bottom-right` 可让电脑前的人选择。省略标题会使用发起人的显示名。最多四个按钮，默认等 45 秒。关闭或超时不会代选。选择发回原会话，可信群里会公开显示。
- `/work effect danmaku --theme "周末" --count 12` 可自动写弹幕，重复 `--text` 可指定多句。默认字号 32，最多 40 条，错开进入，最长显示 60 秒。
- `/work effect floating --text "完成" --position center` 默认字号 96。位置取整块文字的中心，淡入淡出时保持不动。只在实际换行处换行，超长内容会从屏幕边缘裁掉。两种文字都默认白字黑边、透明背景。

效果开始显示时就会回执。配置样例中 `effects.enabled` 默认关闭，使用前请在本机启用。开启 `quiet` 或 Windows 处于演示等状态时可能跳过播放。更多选项见[电脑指令](commands/WORK.md)。

## 本机命令

在程序目录运行 `.\Worker.ps1 --state "数据目录"`，在末尾追加下表中的一项。数据目录请换成启动时的 `state` 路径。

| 参数 | 用途 |
| --- | --- |
| `--status`、`--show 任务号` | 看近期任务或一项任务的详情。终端默认中文，重定向时默认 JSON，可用 `--text` 或 `--json` 指定 |
| `--pause`、`--resume` | 暂停和恢复接单 |
| `--stop 任务号`、`--shutdown` | 请求取消指定任务，或停止本机 Worker |
| `--open 任务号` | 打开 Codex 线程，或显示 DSH 会话编号，方便在对应工作区查找 |

本机的 `--show`、`--stop` 和 `--open` 都接受 8 位短号或完整任务号。短号重复时，可以多输入几位以区分。JSON 输出保留完整任务号。

## 本机存储和任务接续

用 `.\Worker.ps1 --config "配置文件" --state "数据目录" --storage` 查看占用，将最后一项换成 `--cleanup` 预览。先停机再加 `--confirm` 执行。默认保留 30 天，只清理符合条件的独立报告。编辑副本、补丁、可接续工作区和归属不明的文件都会保留。

## 结果与恢复

- 六秒内完成的请求直接给结果。超过六秒还在排队或执行时会有一次进度。提问和审批会及时送达。脚本失败提示与日志分别发送。
- `/work tasks` 查看任务类型和编号。`/work show 任务号` 查看详情、会话选择原因或重新核对未知状态。`show`、`fetch`、`answer`、`apply`、`cancel` 和 `--continue` 都可使用回执中的 8 位短号，也兼容旧的完整编号。短号对应多个任务时，请用提示中稍长的编号核对目标。
- 任务结束与附件送达分开记录。未收到文件时先核对状态，再用 `/work fetch 任务号` 重取。断线后不会自动重跑原任务。
- 锁屏会阻止截图和窗口操作。电脑睡眠期间，同机运行的肥鱼助手和 Worker 都无法处理新请求。唤醒后等待重新连接。
- 重新配对时，用上文的 `setup_work.py --instance 实例目录 --status` 查看状态。`--rotate 新邀请文件` 会撤销旧连接，导入新邀请后重启 Worker。`--revoke` 停用设备。重新启用已停用服务时，先轮换再重启肥鱼助手。

### 官方 Windows Computer Use

本版本验证了官方 `@deepseek-ai/dsh@0.3.0-rc.2` 和 `node-win-x64@24.22.3` 的独立安装。将这两个包安装到受保护的独立目录，保留 peer dependencies。核对供应方发布摘要和 Windows helper 签名。Worker 状态目录下的 `official-cua.json` 需包含 `root`（独立目录绝对路径）、`node`（node_modules/node-win-x64/bin/node.exe 的 SHA-256）和 `cli`（node_modules/@deepseek-ai/dsh/lib/bin.js 的 SHA-256）。不接受聊天传来的可执行路径。升级后重新核对摘要。

每个任务启动独立的 `--profile cua-mcp`，使用 `elicit` 逐项转交应用授权，保留官方的应用选择、窗口对象和程序上下文。Work 通过 DSH 桌面桥在专用 Computer Use 工作区创建原生会话。由 DSH 管理模型循环、上下文和重试。桌面桥不可用时不会自动改走后台。原有登记窗口指令使用项目自带的 Windows UI Automation 代码，仅在明确指定登记工作区和窗口时启用。Windows 文件沙箱为部分隔离，不能保证阻止读取本机其他文件。应只向可信主人开放，避免在敏感应用上测试。
