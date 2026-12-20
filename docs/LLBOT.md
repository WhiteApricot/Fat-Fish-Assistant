# Lucky Lillia Bot 接入 QQ

Windows 与 Linux 使用独立的 LLBot 进程，选择 NTQQ 独立协议模式，通过 OneBot 11 反向 WebSocket 连接同机 AstrBot。无需启动桌面 QQ。一个机器人只能在一台主机运行，切换前停止原核心和 QQ 通信端，关闭原服务自启。Linux 安装与回退见[单机接入](../Linux/OPTIONAL.md#qq-独立协议)。

## Windows 初次接入

1. 完成[基础安装](QUICK_START.md)，登记机器人 QQ 账号和本机 OneBot 监听。准备系统 Node.js 22 或 24，使用[官方 CLI 9.0.13](https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/tag/v9.0.13) 的 Windows x64 ZIP。
2. 按[官方配置](https://luckylillia.com/guide/config)申请签名服务令牌，用只允许当前用户访问的文本文件保存为实例目录下的 `private/llbot-auth.txt`，仅一行。该令牌、LLBot 管理页密码、肥鱼助手的 OneBot 令牌各不相同。
3. 在源码根目录打开 PowerShell，把下面的安装根目录、独立组件目录和 ZIP 路径改为自己的路径。保留原始 ZIP，首次启动需联网安装 NTQQ、OneBot 11 和 FFmpeg 媒体插件。

```powershell
python -B ffa.py --root "C:\FFA" llbot acquire --destination "C:\LLBot" --archive "C:\Downloads\LuckyLillia-CLI-win-x64.zip"
python -B ffa.py --root "C:\FFA" llbot launch
python -B ffa.py --root "C:\FFA" llbot open
```

4. 在本机管理页进入 NTQQ 协议，用登记的机器人账号在手机 QQ 确认登录。确认管理页只对本机开放。检查 OneBot 11 仅启用一条指向肥鱼助手的反向连接，例如 `ws://127.0.0.1:6199/ws`。以当前实例自动生成的端口和令牌为准。
5. 启动肥鱼助手，使用 `llbot status` 和 `llbot verify` 查看运行状态。QQ 在线、OneBot 已连接和账号匹配后，在 QQ 私聊发送 `/help`。只打开管理页不能证明消息能收发。独立停止通信端使用 `llbot stop`。

## 常见问题

- 未上线时核对客户端令牌、手机授权、账号与运行总览里的身份检查。令牌不要粘贴进聊天或日志。
- 文本正常而语音失败时，确认 LLBot 的 FFmpeg 插件已安装、启用。单独安装系统 FFmpeg 不会启用该插件。
- 保持旧目录独立。更换通信端后保留原平台身份与会话，不能复制其他客户端的登录票据。迁移和回退前分别备份实例与 LLBot 数据，核实另一端已经停止。

## QQ 聊天与媒体边界

私聊和群聊共用肥鱼助手的统一身份、权限、人格和记忆。群记忆默认关闭。群聊配置和主人绑定见[账号与权限](PERMISSIONS.md)。

肥鱼助手通过当前账号的 OneBot 消息查询验证引用归属，仅使用当前会话的相邻历史。查不到原消息或校验失败时，引用内容不会进入模型上下文。

QQ 图片、文件或合并转发与同一发言者紧接着发来的文字可以合为一次回复。文件处理完成后才进入模型。附件若不能使用 DeepSeek 文件解析，肥鱼助手会尝试在大小限制内按纯文本读取，不执行 HTML 或脚本。

合并转发读取依赖 LLBot 返回的节点，嵌套节点缺失时以实际可读内容为准。图片、语音、视频和文件的可读程度受平台和模型限制。

通过 QQ 主动发出的提醒支持文本。QQ 原生撤回按机器人、会话、作者和消息 ID 核验，随后取消待发回复，排除相关引用、历史和缓存，并清理已记录的统一记忆。旧消息可通过已有入站记录核验。缺少原作者证据时，只拦截相同来源的迟到消息。

未加好友的用户通过 QQ 群发起临时私聊时，肥鱼助手沿同一临时会话发送添加好友及主人联系提示。普通非好友私聊的送达取决于 QQ 是否允许该路由。

## 签名线路

若独立协议提示签名服务无法连接，先检查系统时间、网络和客户端令牌。按 [LLBot 官方配置](https://luckylillia.com/guide/config) 可在实例的 `private/llbot-sign-cdn.txt` 中写入单行 `china` 或 `cf`，重启通信端生效。仅接受这两条官方线路。文件不存在时沿用客户端已保存的选择。需要恢复默认线路时明确写入 `cf` 并重启。无需修改系统代理、证书或 OneBot 地址。
