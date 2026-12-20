# 接入飞书

在已安装的肥鱼助手中使用 AstrBot 官方内置 Lark 适配器。飞书长连接需要访问飞书开放平台。使用长连接时无需公网入站端口或域名。

## 安装与授权

### 建立长连接

1. 在飞书开放平台创建企业自建应用，添加机器人能力。记下 App ID 和应用密钥。
2. 打开 AstrBot Dashboard 的「消息平台」，添加飞书适配器。填写应用凭证，选择 `socket` 并启用。中国大陆飞书使用 `https://open.feishu.cn`。记下平台实例 ID，保持连接运行。
3. 在开放平台的「事件与回调」选择长连接，在「应用订阅」添加 `im.message.receive_v1`。开通下表权限后，保存订阅并发布版本，把测试账号加入应用可用范围。[飞书事件配置](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)

| 用途 | 应用权限 |
| --- | --- |
| 接收私聊 | `im:message.p2p_msg:readonly` |
| 接收群内 @ 机器人的消息 | `im:message.group_at_msg:readonly` |
| 以机器人身份回复 | `im:message:send_as_bot` |

### 面板核验群管理资格

若希望飞书群主和管理员能在管理面板管理已准入的本群，请为应用开通查看群信息权限 `im:chat:read`。肥鱼助手会在打开群列表和提交操作时按当前账号的 `open_id` 核对[群信息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/chat/get)。仅在本次面板操作中使用飞书角色。若应用权限或返回信息不足，仍可由主人或全局管理员在面板单独授予肥鱼助手群管理员资格。

要在面板管理群记忆正文，应用还需能[查看群成员](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/chat-members/get)，以核对机器人和操作者均在群内。可按需开通 `im:chat.members:read`。调整权限后须发布应用版本。[飞书应用群组权限](https://open.feishu.cn/document/develop-robots/add-bot-to-external-group?lang=zh-CN)

### 登记机器人

通过飞书机器人信息接口取得**机器人自身的 `open_id`**。停止肥鱼助手，打开安装目录下的 `instance/private/ffa-communication.json`。确认 `schema` 为 `2`，在 `providers` 数组中追加下面的对象。已有记录时用逗号分隔，保留原有 QQ 配置。[完整文件结构](../examples/config/ffa-communication.json)

- `instance` 填 AstrBot 的平台实例 ID。
- `bot` 填机器人的 `open_id`。不要填 App ID、操作者的 `open_id` 或群 `chat_id`。

```json
{
  "provider": "astrbot",
  "platform": "lark",
  "instance": "lark-instance-id",
  "bot": "ou_robot_open_id",
  "enabled": true,
  "config": {}
}
```

应用密钥只填在 AstrBot 的凭证配置中。

### 检查私聊和群聊

1. 保存后重启肥鱼助手，在 Dashboard 确认默认聊天模型。用可用范围内的同组织账号私聊机器人，发送 `/help`。收不到指令说明时，检查已发布版本是否包含接收消息事件，再检查连接状态。
2. 新实例在私聊发送 `/owner` 并按提示验证。已有 QQ 身份时，按[双平台绑定](DUAL_PLATFORM.md)共享记忆和偏好。
3. 主人在群里原生 @机器人并发送 `/whitelist add`，再在原群 @机器人发送 `/confirm`。获准后试发「@机器人 你好」。读取普通群消息和附近历史需要额外的[飞书消息权限](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1)。

## 引用、合并转发与语音条

- 在当前会话引用一条消息后可针对其内容提问。作者、上游引用和邻近历史的读取取决于应用权限和当前会话的访问范围。
- 在私聊发送一条合并转发可直接请求摘要。也可在私聊引用该条消息后提问，或在已获准的群内引用该消息并 @机器人。可读取最多四层的转发记录，正文按顺序区分发言者。撤回、权限不足和超出范围的条目会标明缺失。转发副本中的图片、语音、视频和文件资源受飞书读取限制。[飞书获取消息接口](https://open.feishu.cn/document/server-docs/im-v1/message/get) · [飞书消息 FAQ](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/guide/faq)
- 语音通过 DeepSeek ASR 转写。在私聊可直接发送飞书原生语音条。在已获准的群内先发语音条，再在 90 秒内由同一账号 @机器人。应用需要接收普通群消息的权限，才能收到 @ 之前的语音条。识别出错时会提示重试或改用文字。

## 回复与响应时间

- 普通文字收到后立即处理。同一会话内，同一发言者可在回复提交前补充文字，助手会用合并后的内容重新生成。管理写操作开始执行后，补充消息进入下一轮。飞书普通聊天从最近一条消息的接收时间起设定 3～5 秒的随机回复期限，模型处理同时进行。单轮最多开放合并 12 秒。显式命令直接执行。模型和平台接口耗时可能延后实际显示。
- 自然语言管理的系统回执提交后，普通人格回应按句末标点与换行分条发送。操作状态以系统回执为准。 [聊天指令](COMMAND_REFERENCE.md)

## 流式回复、提醒与撤回

- 在 AstrBot 启用聊天流式输出并授予飞书应用相应 CardKit 权限后，支持流式的回复可逐步填充卡片。卡片创建失败时可退回普通消息。已尝试提交的卡片若发生错误，可能留在会话中，服务记录发送结果以避免重复回复。
- 从私聊或获准群创建的提醒可在肥鱼助手重启后投递到原会话，无需先发新消息。若平台适配器尚未就绪，提醒等待恢复。若曾尝试投递但结果不明，使用 `/remind show 编号` 查看执行记录。
- 如需让长连接上的飞书撤回同步到肥鱼助手统一记忆，请在开放平台订阅 `im.message.recalled_v1`，授予读取消息所需的权限并发布新版。撤回按原消息的会话和作者匹配，适用于启用该版本后已由肥鱼助手接收并登记的消息。旧消息可以通过当前会话的记忆管理功能处理。[飞书消息事件与权限](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1)

如果飞书没有送达撤回事件，请用 [记忆管理命令](MEMORY.md)核对并删除相关记录。

飞书的群准入也可在 DeepSeek Harness「设置 → 肥鱼助手 → 平台准入」里选择该飞书实例后管理。群内权限和飞书接口授权仍按上述条件执行。
