# Linux 可选组件与运行边界

以下命令在源码根目录执行。保持单实例，同一真实账号切换前先停旧端。需要连接 Windows 电脑时请按[远程 Work 配对说明](../docs/WORK_WINDOWS.md#连接远程实例)操作。不要把 Windows 的运行目录、环境变量和平台登录材料直接复制到云端。

## 本地记忆

在服务账户下停止核心和原有 embedding 服务。准备 b11946 的 Ubuntu x64 CPU 发行包与仓库清单中的 BGE small zh 1.5 F16 权重，脚本按 SHA256 校验。模型再分发条件待核对，仓库不含权重。运行以下命令配置回环服务，凭据在实例 private 目录生成。

```bash
bash Linux/embedding.sh /绝对路径/llama-b11946-bin-ubuntu-x64.tar.gz /绝对路径/bge-small-zh-v1.5-f16.gguf
source Linux/common.sh
system enable fat-fish-embedding.service
```

在核心正常停止时，以服务用户运行 `/opt/fat-fish-assistant/runtime/venv/bin/python -I -B Linux/configure-deepseek.py` 登记对话模型。LivingMemory 还需要可用的聊天模型，单独安装向量服务无法完成初始化。按使用意愿设置实例 private/ffa-living-memory.json 的 enabled 与 content_cards。服务就绪、模型能生成 512 维向量、真实平台绑定后记忆引擎可用是不同的检查。核心启动后再核对管理面板的长期记忆状态。

## DeepSeek Harness

从管理员控制的干净源码执行 `sudo bash Linux/install-sdk.sh`。它使用固定的 Node 24.22.1 和 npm 锁文件安装 0.2.2-rc.5，不执行第三方安装脚本。独立的 systemd socket 只允许服务账户组访问，每次启动使用动态用户、私有网络及临时工作目录。模型请求通过有限数量的单次套接字交给宿主的模型代理，真实密钥不进入 SDK。只支持只读 SDK 配置，不允许任意 shell、文件工具或未审核的配置补丁。原有 Bubblewrap 启动器仍可独立选用，本方案不要求调整 AppArmor。

在停机实例中准备服务账户可读的 private/deepseek-key.txt，权限 0600。以服务账户执行下列命令登记运行时，已有配置须手动核对。注册后确认 Bilibili 平台选择符合预期，避免未授权启动日程。

```bash
source Linux/common.sh
"$python" Linux/register-dsh.py "$instance"
```

## QQ 独立协议

在 Ubuntu 24.04 x86_64 上先完成[单机安装](README.md)。只在原实例、原 QQ 通信服务与其自启均已停用后切换。以下命令用 fatfish 账户从源码根目录执行。准备[客户端令牌](https://luckylillia.com/guide/config)，用安全文件传输将令牌作为单行文本存入 `/var/lib/fat-fish-assistant/instance/private/llbot-auth.txt`，权限设为 0600。

从[官方 9.0.13 发行页](https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/tag/v9.0.13)取得 LuckyLillia-CLI-linux-x64.zip。使用绝对路径，安装会检查 SHA-256。默认目录为 `~/llbot-9.0.13`。脚本拒绝覆盖已有目录或同名用户服务。曾手动部署同名测试服务时，先停用该服务并备份服务文件与数据，把旧单元移出用户服务目录，再执行 `systemctl --user daemon-reload`。

新实例先绑定机器人 QQ 号码。将下面示例号码换成机器人的账号，勿填主人号码。脚本在没有 QQ 适配器时生成独立令牌并建立回环监听 `127.0.0.1:6199`，保留飞书和模型配置。已有受管监听且已绑定账号的实例可以跳过绑定步骤。若运行总览中已取消勾选 QQ，先重新启用 QQ，再停止核心并安装。

```bash
bash Linux/ffa.sh stop
bash Linux/ffa.sh llbot-bind 123456789
bash Linux/ffa.sh llbot-install "$HOME/LuckyLillia-CLI-linux-x64.zip"
bash Linux/ffa.sh start
bash Linux/ffa.sh panel-restart
```

登记服务时会在本机面板配置内记录 `llbotHome`。旧版配置需要服务用户目录中只有一套符合命名规则的安装。若保留多个版本，请核对注册服务后将 `llbotHome` 指向实际安装的绝对路径，并重启面板。卸载登记后控制台不再向该服务发起登录。

首次启动会联网安装 NTQQ 独立协议、OneBot 11 和 FFmpeg 插件。WebUI 只监听回环地址。管理页密码由安装器随机生成，只可通过可信的本机或 SSH 终端查看 `~/llbot-9.0.13/bin/llbot/data/webui_token.txt`。请勿发送密码、二维码或签名服务令牌。

在自己的电脑执行 `ssh -N -L 127.0.0.1:13080:127.0.0.1:3080 用户名@主机`，打开 [LLBot 管理页](http://127.0.0.1:13080/)，用手机 QQ 确认机器人账号。执行 `bash Linux/ffa.sh llbot-check` 检查插件、反向连接、近期 Core 运行证据及账号匹配。再私聊机器人发送 `/help`。[聊天与权限](../docs/LLBOT.md#qq-聊天与媒体边界)

- `llbot-start`、`llbot-stop`、`llbot-restart` 单独控制 QQ 服务。登记后 `start`、`stop`、`restart` 联动核心和 LLBot。需要自启时再执行 `enable`。运行总览中取消勾选 QQ 不会退出已登录的客户端，请另行停止 LLBot。停用 QQ 后再次启动将跳过 LLBot，重新启用后可单独启动。
- 核心备份不包含独立 LLBot 数据目录。维护前先停止用户服务，另行保护该目录及其凭据。不要把登录数据拷贝到其他主机。
- 回退时先执行 `bash Linux/ffa.sh llbot-remove` 停止并解除服务登记，再重启面板。安装目录和登录数据保留。重新登记原目录可用 `bash Linux/ffa.sh llbot-install --reuse`。返回旧主机前还需关闭新核心、自启和面板。

## 管理端

面板默认仅在本机提供 HTTP 入口。另有[可选 HTTPS 公网入口和分级访问](../docs/PANEL_ACCESS.md)。[旧版反向代理示例](nginx-panel.conf)仅供本机测试，禁止将该配置直接用于公网，避免丢失来源和本机权限边界。
