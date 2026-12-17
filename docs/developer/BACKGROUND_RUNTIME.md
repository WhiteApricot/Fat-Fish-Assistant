# 外部任务和 DeepSeek Harness 运行时

一次后台阅读可以跨越多个调度轮次。[ReadScheduler](../../src/fat_fish/tasks/scheduler.py) 唤醒执行器，[ReadExecutor.run_once](../../src/fat_fish/tasks/executor.py) 处理一个有时间上限的步骤，[TaskStore](../../src/fat_fish/tasks/store.py) 保存租约与检查点。

处理器返回的 `ReadSlice` 包含结果文档，还可携带下次继续时间、失败标记或截图。

以账号回复为例，执行器根据检查点选择下一步。先读取通知、核实回复目标。如果触发原因是已核实的提及，还要判断意图。随后补充公开证据、生成草稿、派发回复。排查中断时，可按顺序检查 `notices`、`reply_proof`、`mention_intent`、`reply_context` 和 `reply_text`。派发结果另查[互动账本](BILIBILI_INTERACTION.md)。

## 任务与资源

外部后台执行器按持久租约执行切片。超时后等待处理器完成清理，再释放全局槽。崩溃恢复先核对同机的 PID 与创建时间，再验证记录的 Windows Job 或 Linux cgroup v2 已无旧进程。失效的 leased 任务恢复已保存检查点，cancelling 转为 cancelled。租约缺少证明、外部 cgroup 不匹配、或同一次 Linux 启动中存在未受 cgroup 约束的工具时，继续保留围栏。

同机 Linux 已重启可确认旧进程无法存活；平台写入仍由原账本决定，只读对账不会重发。 [Windows Job](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) · [Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)

### 工具进程如何随任务退出

固定 BiliWhale 命令沿用相同的受控进程树。Windows 在释放启动握手前将子进程加入带名称的 Job，Linux 在启动工具前进入已配置的 cgroup。配置有 cgroup 的 Linux 恢复只清理租约记录的工具子组。未配置 cgroup 时，进程组清理只用于当前执行者所见的退出和取消。

Windows 读取工具先回收 Job Object 子进程，再在两秒内重试临时目录的 Windows 共享或访问冲突。持续失败向调用方报告，读取结果不会被当作成功。

Linux 上的 DSH SDK 和 BiliWhale 工具通过独立进程组启动，派生进程继承至少 10 的 niceness 与禁用核心转储的限制。聊天宿主的优先级不变。进程组负责当前进程树清理，资源上限由部署配置的 cgroup 提供。

Linux 的 `FFA_EXTERNAL_CGROUP` 指向管理员预先创建的 cgroup v2 子树，启用 CPU、内存和 PID 控制器并设置总内存上限。每个工具子组限制 640 MiB、64 个进程和一个 CPU 的带宽，内存达到 512 MiB 时开始控制压力。进程在运行工具前进入子组，退出后等待子组清空。清理异常时宿主暂停创建新的子组。 [systemd 示例](../../examples/config/ffa.service) · [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)

Linux 每三秒检查主机可用内存和队列磁盘空间。可用内存低于 384 MiB 或队列卷低于 256 MiB 时，暂停领取最低优先级的后台任务。已领取的切片继续结算和清理，交互优先任务及普通聊天保持各自的运行路径。

### 调度、暂停和重启

`ReadScheduler` 是可唤醒的调度循环。运行中的任务由 `TaskStore` 以持久租约和检查点管理。关闭时停止领取并等待当前切片及工具进程清理，后续队列可在下次启动继续。调度器为较高优先级的人工作业和自动作业保留各自的调度条件。

B 站任务在 `OwnerReadTasks` 取得当前账号、授权和租约后，调用对应处理器。`bili_exploration` 选取候选、按分 P 保存证据，并将已覆盖的内容交给摘要、记忆卡和推荐步骤。`bili_reply_tasks` 分别接收平台通知或主人发起的互动，两条路径通过 `bili_reply_steps` 共享意图判定和公开证据收集。

每个入口按自己的配置决定下一候选、等待或结束。它们在授权版本或 Bot 账号改变后停止使用旧检查点。写入结果以原生回执为准，重启继续读取已保存证据和操作状态。 [探索](../../src/fat_fish/tasks/bili_exploration.py) · [自动回复任务](../../src/fat_fish/tasks/bili_reply_tasks.py)

队列启动时核对数据库版本。当前初始布局通过校验后登记版本，随后按版本加载。在途任务使用保存的检查点；已停用的按链接监听任务只结束未完成项。旧队列格式需在实例停止后单独处理，转换步骤见运维实现。 [发布切换与恢复](MANAGEMENT_RUNTIME.md#发布切换备份与换机)

## DSH 协议和证据范围

`DshStdio` 调用要求有确定的程序、隔离工作目录和环境。超时或协议失步后销毁连接，默认拒绝反向请求。Windows 在握手前把子进程加入关闭时清理的 Job Object，并在异常终止后等待进程数归零。

DSH 0.2.2-rc.5 的 sdk-minimal 探测使用 deepseek-official 路由。正常退出先请求 SDK shutdown。Windows 强制退出等 Job Object 的活动进程数归零，再释放运行时。连续取消只等待同一项清理，直到进程组退出或报告无法确认清理。握手通过只证明协议与进程生命周期可用。

DSH 会话 ID 由实例、主体、会话和任务确定。恢复使用匹配的检查点 ID，接收端过滤其他会话的通知。会话由当前平台的只读运行配置接入。摘要提取要求已确认的用户消息、同一回合的助手正文和完成终态。固定版 SDK 的运行时上下文快照用于协议分类，摘要须回到同一轮已入队的原消息。

### 只读工具与证据传递

DSH 0.2.2-rc.5 候选只读运行使用 sdk-minimal 与 dsh_readonly.patch.yml。补丁关闭内置 Shell、文件、工作目录、资源和供应商扩展工具，并停用依赖该扩展服务的远端 Session 日志和软件包清单插件。必须配置独立 DSH Home 和最小环境。SDK 启动、模型回合及操作系统隔离分别检查。DSH 只读失败按启动、初始化、回合或关闭记录阶段、耗时及异常类型，日志不包含任务提示、回执正文和凭据。

Linux 启动器可设置 `FFA_DSH_SCOPED_EVIDENCE=1`，让摘要切片通过一个 MCP 只读工具取得当前任务的公开证据。工具使用实例私有工作区内权限为 0600 的 Unix Socket，逐次复核授权并只交付一次。启动器在隔离环境内保留相同绝对路径及 `/usr/bin/python3`。工具调用、回读及完成回执须对应同一轮。登录受限材料交给获准的私聊写作路径，DSH 公开摘要入口仅接收已核验公开可见的材料。请求是否携带登录凭据与内容是否公开分别判断。

摘要默认限时 18 秒，`FFA_DSH_SLICE_SECONDS` 可设为 18 至 40 秒，还受外部队列单切片上限和单重任务限制。配置启动器后，队列启动时可领取一次最多 75 秒的 SDK 就绪检查。检查不打开业务会话，也不传模型密钥或证据。握手失败时保留普通聊天与适用的只读流程。关闭时撤销就绪租约并等待工具退出。

### 宿主接入和启动配置

后台摘要默认关闭。启用前先验证隔离启动器，再由宿主向 `PlatformGateway` 注入 `DshEvidenceSummarizer`。队列先保存原始材料，再安排单独的摘要任务。重启后可从已保存的材料继续。即使预算不足或生成失败，原始材料仍会保留。授权撤销后停止交付。

Linux 宿主可配置 FFA_DSH_READONLY_LAUNCHER 与 FFA_DSH_READONLY_LAUNCHER_SHA256，Core 每次校验启动器并传入实例私有目录内的一次性目录、只读配置和作用域 ID。示例会替换沙箱中的 /tmp，因此工作区的绑定源需位于该临时挂载之外。仅专用 FFA_DSH_MODEL_API_KEY 可进入子进程，平台凭据与宿主环境不继承。

无网络探测可用 [dsh-readonly-bwrap.sh](../../examples/config/dsh-readonly-bwrap.sh)。Linux 模型验收可用 [dsh-deepseek-bwrap.py](../../examples/config/dsh-deepseek-bwrap.py)，将该文件可执行地安装在受管目录并用其 SHA256 配置启动器。

安装固定 DSH 到 /opt/deepseek-harness，并使 /usr/bin/bwrap 可用。配置专用 FFA_DSH_MODEL_API_KEY 后，可信启动器在沙箱外持有真实密钥，沙箱通过私有 Unix Socket 访问 DeepSeek 官方 Anthropic 兼容接口。模型仅允许 DeepSeek Flash，工具仅允许当前 FFA 证据桥。

每个进程最多四次模型请求，单次输入 128 KiB、响应 512 KiB。就绪握手没有模型访问。所有 DSH 调用默认关闭，生产实例先通过短程 SDK、模型与清场冒烟再启用。

Windows 原生模式使用官方 DeepSeek Harness 桌面包中的 SDK。初始化后可从项目根目录用管理 Python 登记已安装的受管版本，安装位置不限。登记工具用 [Windows 运行时锁](../../manifests/dsh-windows-runtime.json)核验 `DeepSeek Harness.exe` 和 `resources/app.asar`，然后更新实例任务环境配置并保留旧配置备份。更换官方版本时，须重新核对两件文件、验证 SDK 与隔离行为，并更新锁。

```powershell
python -m fat_fish_management.dsh_windows_setup --instance "D:\Feiyu\instance" --app-dir "D:\Apps\DeepSeek Harness"
```

Windows 原生模式只接收已准入的公开提示证据。SDK 进程运行在独立的 Windows AppContainer 和 Job 中，以受限管道完成 SDK 通信和模型代理。实际密钥留在宿主代理内，子进程仅有会话占位凭据。SDK 握手检查协议与生命周期，不代表选题和模型回合已通过。已有 WSL 配置可继续读取。兼容模式用 `FFA_DSH_WSL_COLD_SECONDS` 管理 90 至 115 秒的客体冷启动预算。两种 Windows 模式与 Linux 原生模式继续使用持久重任务租约。

可在实例私有目录建立 `ffa-dsh-runtime.json` 持久启用运行时。公共字段为 `version`（1）、`enabled`、`runtime`（`windows`、`linux` 或 `wsl`）、`launcher`（绝对路径）和 `sha256`。Windows 原生另需 `asar_sha256`，WSL 兼容另需 `wsl_distro` 和非 root 整数 `wsl_uid`。

`model`、`slice_seconds`、WSL 的 `cold_seconds` 和 Linux 的 `scoped_evidence` 可按需设置。`use_instance_deepseek_key` 为 true 时使用实例已有模型凭据。配置文件拒绝内联密钥。设置启动器路径、SHA256 或 Windows 后端识别变量时，运行时从环境变量整组读取，配置文件不参与合并。

只设置 `FFA_DSH_MODEL` 或 `FFA_DSH_MODEL_API_KEY` 不会覆盖实例配置。使用实例配置时可设 `enabled` 为 false 停用。主机与后端不匹配时，任务环境保持不可用，常规平台读取仍可用。

省略 `model` 时使用 DeepSeek 官方推荐的 `deepseek-flash`。重新登记 Windows 原生运行时会沿用实例已有的模型选择。Windows 模型代理和 Linux 隔离模型示例继续接受显式配置的 `deepseek-v4-flash` 兼容别名。两者使用官方 Anthropic 兼容 Messages 端点 `https://api.deepseek.com/anthropic/v1/messages`。

[DeepSeek 模型说明](https://api-docs.deepseek.com/quick_start/pricing/) · [Messages 端点](https://api-docs.deepseek.com/guides/build_a_chatbot/)
