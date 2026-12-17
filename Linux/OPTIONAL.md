# Linux 可选组件与运行边界

以下命令在源码根目录执行。保持单实例，同一真实账号切换前先停旧端。Worker 用于操控 Windows 设备，单机 Linux 验收不包括该设备。不要把 Windows 的运行目录、环境变量和平台登录材料直接复制到云端。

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

## SnowLuma 登录前准备

服务账户执行 `python3 Linux/snow-preflight.py /绝对路径/SnowLuma-v2.4.2-linux-x64.tar.gz /新目录`。仅接受本轮固定摘要的 2.4.2 Linux x64 归档，检查归档路径、ELF 目标、Node 版本和启动器语法。不会启动 QQ、登录或执行注入。需另行核对用户许可、官方客户端、图形会话和管理员控制台。登录成功及真实消息回执应单独验收。

## 管理端

优先按[单机指南](README.md)使用 SSH 转发。可选的 [Nginx 配置](nginx-panel.conf) 测试目标为 https://localhost:6443，默认仅回环监听。需要自备可信证书。公开部署前同步修改域名、端口、Host、Origin 和证书路径，只在入口验证通过后才转写为本机面板来源，保持核心与管理后端为回环地址。切勿直接转发 6210 或 6185 至公网。凭据与会话失效须经真实浏览器验证。
