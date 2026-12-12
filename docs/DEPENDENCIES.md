# 安装前要准备什么

Windows 10/11 x64 用户从[快速开始](QUICK_START.md)进入双击安装向导。准备 DeepSeek API Key 和机器人 QQ 号。向导会下载 Python、AstrBot、管理页和常用插件。如果 Windows 提示缺少 Microsoft 运行库，按提示补齐。

## Windows 安装依赖范围

| 想用的功能 | 需要做什么 |
| --- | --- |
| 日常聊天和语音转写 | 使用默认安装。语音转写使用 DeepSeek，可以跳过本地模型。 |
| 本地长期记忆检索 | 在向导询问时选择安装可选组件，详见[记忆设置](MEMORY_OPERATIONS.md)。 |
| QQ | 准备腾讯官方 QQ 客户端，按[QQ 接入](SNOWLUMA_WINDOWS.md)单独安装官方 SnowLuma Full。包内带 Node。 |
| 飞书 | 按[飞书接入](LARK.md)准备应用凭据、权限和事件订阅。 |

安装前请阅读[第三方声明](../THIRD_PARTY_NOTICES.md)。SnowLuma 请使用官方原包，通过官方启动器和管理页登录、设置和管理数据。

## Linux Core 安装与服务

自行部署 Linux 服务时，请按 [Linux Core 部署指南](developer/LINUX.md)检查系统版本、准备独立目录并配置服务。

## Windows Worker 离线构建

在 Windows x64 构建机上使用 Python 3.12，预装 setuptools 69 或更高版本及 wheel。将 aiohttp、Pillow 和传递依赖的兼容 wheel 放进同一离线目录。需要完整项目检索时，再放入以下官方原包，保留文件名，无需解压。

| 功能 | 原包 |
| --- | --- |
| 文件和目录枚举 | [fd-v10.2.0-x86_64-pc-windows-msvc.zip](https://github.com/sharkdp/fd/releases/download/v10.2.0/fd-v10.2.0-x86_64-pc-windows-msvc.zip) |
| 文本搜索 | [ripgrep-14.1.1-x86_64-pc-windows-msvc.zip](https://github.com/BurntSushi/ripgrep/releases/download/14.1.1/ripgrep-14.1.1-x86_64-pc-windows-msvc.zip) |
| PDF 文本层读取 | [pypdf-6.4.2-py3-none-any.whl](https://pypi.org/project/pypdf/6.4.2/#files) |

在仓库根目录执行以下 PowerShell 命令，示例使用已有的 wheelhouse 和新的输出目录。

```powershell
.\worker\windows-worker\scripts\Build-Worker.ps1 -Wheelhouse .\wheelhouse -OutputDirectory .\worker-build
```

[构建脚本](../worker/windows-worker/scripts/stage_search.py)固定了可选原包的 SHA-256。缺少某项时会跳过该组件，校验失败则中止构建。缺少 fd 或 ripgrep 时可用 Python 搜索，缺少 pypdf 时无法提取 PDF 正文。三项合计增加约 12 MB 安装空间。将生成的 Fat-Fish-Windows-Worker-x64.zip 完整解压，在解压后的 windows-worker 目录运行 `.\Install-Worker.ps1` 即可离线安装。许可见 [Worker 第三方声明](../worker/windows-worker/THIRD_PARTY_NOTICES.md)。
