# 从聊天操作 Windows 电脑

先按 [Windows 电脑设置](../WORK_WINDOWS.md) 配对电脑，登记可用目录、脚本、窗口和共享区域。发送 `/help work` 看自己的菜单，`/help work project get` 可查具体用法。下文的 reports、demo、editor 等是示例别名，请换成本机登记的名称。

下文的任务号和来源任务号都可直接用回执中的 8 位短号，例如 `12ab34cd`。查询、取件、回答、应用补丁、取消和接续任务都接受旧的完整编号。若多个任务的前 8 位相同，请用 `/work show` 核对提示中稍长的编号，再选择目标。

| 谁在什么地方发 | 能做什么 |
| --- | --- |
| 主人私聊 | 使用已启用的电脑功能。收文件、覆盖和窗口操作请用 QQ 私聊 |
| 全局管理员私聊 | 查看共享区域、播放主屏彩蛋，`/work fetch 任务号` 重取自己在原私聊请求的共享截图 |
| 可信 QQ 群内的有效成员，包括在群内操作的主人 | 仅共享区域截图和主屏彩蛋。截图、按钮选择和回执全群可见 |
| 其他群、普通成员私聊 | 无电脑权限 |

群内会复核成员资格和信任状态。请先检查共享区域内是否有私人信息。群授权步骤见[群管理](ACCOUNT.md)。

## 管理电脑功能

仅主人可在 QQ 或飞书私聊中直接发送以下斜杠指令。电脑和主人管理面板共用这些开关，任一端关闭的功能都能在另一端重新开启。

| 指令 | 作用 |
| --- | --- |
| `/work features` | 按类别列出设备上报的全部功能、标识和开关状态，显示设备是否暂停 |
| `/work features screen.capture status` | 只查看截图开关 |
| `/work features screen.capture off` | 关闭截图 |
| `/work features screen.capture on` | 开启截图 |

将 `screen.capture` 换成列表中的任一功能标识即可管理对应功能。功能不可用时，请检查设备配置及上级开关。设备暂停只能在电脑上解除。指令不会修改连接、授权、目录或脚本内容。只有设备确认更改后才会提示成功，如果未收到确认，请先查询状态。

设备的 `effect.play` 控制电脑是否播放彩蛋。`/work effects` 另外控制助手是否发起彩蛋任务，两个开关都要开启才能播放。

## 查看画面和播放彩蛋

- `/work screenshot shared` 取已共享的画面。主人可用 `/work status` 看设备状态，`/work screens` 列屏幕，`/work screenshot primary` 截主屏，也可换成显示器编号或窗口别名。`/work screenshot primary describe` 请求解读画面。
- 主人私聊可直接说「截一下 Typora 窗口，告诉我里面写了什么」，或发 `/work screenshot window:Typora describe`。也可直接写应用名，如 `/work screenshot Typora`。不加 `describe` 时只截图。匹配到多个窗口时，引用提问回复序号，或发 `/work answer 任务号 序号`。无法确认目标时不会改截主屏。
- `/work effect fireworks --seconds 5` 放五秒烟花，换成 `hearts` 显示爱心。`/work effect floating --text "周末快乐" --position center` 居中显示文字。`/work effect danmaku --theme "毕业" --count 12` 生成滚动弹幕，也可重复传 `--text` 自填文字。主人可选 `primary`、`all` 或 `display:N` 指定屏幕。
- 在 QQ 或飞书发 `/work effect popup --text "现在开始吗？" --button 开始 --button 稍后`，让电脑前的人点选。最多四个按钮，默认等待 45 秒，超时不会自动选择。
- 主人用 `/work effects status` 查看总开关，`/work effects on` 开启，`/work effects off` 暂停并保留分项设置。单项用 `/work effects popup off`，也可换成 `on` 或 `status`。

### 播放和开关怎么区分

`effect` 播放一次，`effects` 修改以后能否播放。比如 `/work effect hearts` 播放爱心，`/work effects animation off` 同时关闭爱心和烟花。只有主人能在私聊修改开关。

| 分项 | 查看命令 | 控制的内容 |
| --- | --- | --- |
| 动画 | `/work effects animation status` | 爱心、烟花共用开关 |
| 弹窗 | `/work effects popup status` | 消息和按钮选择 |
| 弹幕 | `/work effects danmaku status` | 滚动文字 |
| 浮现文字 | `/work effects floating status` | 固定位置淡入、淡出的文字 |

把 `status` 换成 `on` 开启，换成 `off` 关闭。若总开关已关闭，单独开启某一项后仍要开启总开关。

## 查找、收发和运行文件

| 想做的事 | 主人私聊示例 |
| --- | --- |
| 看目录、找文件、取回原件 | `/work list reports 五月` 可省略子目录。`/work find reports 周报` 找到后用 `/work get reports "五月/周报.txt"` |
| 把 QQ 附件放到电脑 | 引用本人发的文件，发送 `/work save inbox`。若 90 秒内同一私聊只有一份可用文件，可用 `/work save inbox recent` |
| 替换同名文件 | 引用原附件发 `/work overwrite inbox` 或用 `/work overwrite inbox recent`，核对目标路径和文件名再确认 |
| 运行已登记脚本 | `/work run train {"epochs":2}`，无参数可省略末尾的 JSON |
| 给常用项目取名 | `/work project remember "G:\My Projects\Python" Python学习`，用 `/work project list` 查看，`/work project forget Python学习` 移除别名 |
| 在项目里查找、取回或运行 | `/work project find Python学习 迭代器`、`/work project get Python学习 lesson9.py`、`/work project run Python学习 train.py`。有多个候选时先选文件，运行受本机授权和审批限制 |

### 按多条线索找文件

在主人私聊用 `/work project find 项目 [筛选] [关键词]` 查文件，想拿原件就把 `find` 换成 `get`。没有项目名时填 `-`，只在电脑已授权的目录中查找。筛选写在关键词前面。

在主人私聊里，`project find` 只列结果。引用结果时，可以用自己的话描述想要哪一份、是否要发原件或同时说明内容。若需要澄清，接下来两分钟内可在同一私聊用下一条消息补充目标。无法核验旧列表时，请重新查找。自然语言重试只复用同一会话、同一台电脑十分钟内可核对的项目取件失败记录。

取回文件时，助手会先核对平台是否受理发送。如果仍在处理，约六秒后会提示进度。平台受理并不代表你已下载。短文本会标明已读范围，较长的文件可以先给出节选。请在同一主人私聊直接引用文件，或在十分钟内追问内容。可用的原件将按聊天附件流程重新读取，过期或校验失败时请重新取件。

模型无法判断取件意图时不会自动发送文件。可用 `/work project get` 显式指定项目和文件。

| 要查什么 | 示例 |
| --- | --- |
| 昨天修改的实验日志 | `/work project find 实验 --type log,out --date yesterday` |
| 某个目录里提到两个人名的文档 | `/work project get - --location 阅读 --type docx,pdf 贾宝玉 薛宝钗` |
| 一段时间内的演示文稿 | `/work project find - --from 2026-05-01 --to 2026-05-31 --type pptx 共享单车` |

日期包含起止当天。可只填一端。`--date` 也接受具体日期，不能和日期范围一起用。修改日期与实验实际完成时间可能不同。

遇到同名项目时，引用候选消息回复编号。比如 `2 记住` 会选第二项并保存目录。只剩一个待确认的脚本时，`/confirm` 允许本次运行。若提示提供「同意 登记脚本」，这样回复可授权以后执行同一个版本。仅记住目录不会授权运行脚本。

## 委托任务与审批

### 选择模型和会话

用 `/work models` 看两个引擎的模型和思考强度，也可用 `/work models codex` 或 `/work models dsh`。例如 `/work agent codex --new demo 检查日志` 发起新任务。继续时用 `/work agent codex --continue 12ab34cd demo 解释第二处错误`。引擎后可选 `app` 或 `background`，工作区名前可加 `--model 模型名 --effort 强度`。
### 编辑项目和操作窗口

QQ 主人私聊可直接描述要操作的应用和目标，或发 `/work computer --native 操作要求`。核对原文预览，发 `/confirm` 后由官方 DSH Computer Use 处理，发 `/cancel` 放弃。Work 将任务交给 DSH 桌面端的 Computer Use 工作区，模型请求次数、上下文管理和重试由 DSH 处理。无需登记工作区或指定项目引擎。桌面桥不可用时不会自动改用后台重跑。应用访问授权由官方组件发起，请引用对应问题按序号选择。关闭应用可能涉及未保存的内容，遇到保存提示时先核对再决定。

原生任务使用独立的临时目录和官方文件沙箱。Windows 下文件沙箱只提供部分隔离，应用内容可能交给模型处理。仅在可信电脑上启用。模型通路接受文字和辅助功能树，图片不转成文本发给模型。需要直接查看画面时使用截图命令。


需要改文件时用 `/work edit dsh demo 修正标题`。默认在应用会话中编辑，可以在引擎名后加 `--background` 选择后台编辑，或用 `--app` 明确在应用中编辑。需要人工应用时，用 `/work fetch 来源任务号` 取补丁，发送 `/work apply 来源任务号`，看完完整改动后再确认。

### 查询和回答任务

用 `/work tasks` 看任务，`/work show 任务号` 看详情。`/work cancel 任务号` 请求停止，`/work fetch 任务号` 重取附件。
单独发送选项序号不会授权电脑操作。请引用提问直接回答，或发 `/work answer 任务号 选择第一项`。需要审批时引用对应提示回复「同意」或「拒绝」。仅一项待审批时也可发 `/confirm` 或 `/cancel`。收到转交回执后，继续等电脑返回执行结果。

[返回指令目录](../COMMAND_REFERENCE.md)
