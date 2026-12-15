# Worker 依赖说明

Windows Worker 的构建与安装保留 aiohttp、Pillow 及传递依赖 wheel 原包。每个 wheel 自带的许可证和声明随包保留，版本与校验值见发行包的 SHA256SUMS.txt。

DeepSeek Harness、Codex 和官方 DSH Windows Computer Use 组件由用户独立配置。登记窗口兼容指令使用项目内的 Windows UI Automation 实现，无需第三方桌面控制提供者。Worker 使用本地适配及独立配置，分别遵守原发行物的许可证。发行包中的 DSH 插件是本项目对宿主的接入代码。

## 可选的本地检索组件

- [fd 10.2.0](https://github.com/sharkdp/fd/releases/tag/v10.2.0) 采用 MIT 或 Apache-2.0 许可。原版 Windows x64 可执行文件随附 fd-LICENSE-MIT 和 fd-LICENSE-APACHE。
- [ripgrep 14.1.1](https://github.com/BurntSushi/ripgrep/releases/tag/14.1.1) 采用 MIT 或 Unlicense 许可。原版 Windows x64 可执行文件随附 rg-COPYING、rg-LICENSE-MIT 和 rg-UNLICENSE。
- [pypdf 6.4.2](https://pypi.org/project/pypdf/6.4.2/) 采用 BSD-3-Clause 许可。原始 wheel 中保留 LICENSE。

构建时校验上游归档的 SHA-256。可执行文件和声明保存在 Worker wheel 的 fat_fish_worker/search_bin 目录，PDF 依赖以单独的 wheel 分发。
