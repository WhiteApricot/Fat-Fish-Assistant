# Windows 一键启停

## 已配置独立管理面板或 DeepSeek Harness

1. 在本目录新建 UTF-8 文本文件 `instance.txt`，只写一行本机配置文件的绝对路径，例如 `C:\FFA\instance\private\panel.json`。也可填写 DeepSeek Harness 插件副本的 `local-instance.json` 路径。不要加引号。请使用本机受信任的配置，确保其他用户没有写权限。
2. 配置需要对应同一实例的 `directory` 和 `python`，分别指向实例的 `private/ffa-dsh-bili-settings` 目录与受管的 `python.exe`。可指定 `llbotPort`、`llbotRoot`。控制程序固定使用本仓库的 `fat_fish_management/desktop_controls.py`。详见[面板配置](../docs/OPERATIONS.md#独立管理面板)。
3. 双击 [Start-Fat-Fish-Assistant.cmd](Start-Fat-Fish-Assistant.cmd) 按已保存的平台选择启动核心，重复启动会复用已运行的核心。双击 [Stop-Fat-Fish-Assistant.cmd](Stop-Fat-Fish-Assistant.cmd) 正常停止核心。受管 LLBot 随核心停止，独立管理面板和其他桌面应用保持原状态。启动核心不代表平台已登录，请从面板核对连接状态。

两个入口也可在命令行传入 `-Config "配置文件绝对路径"` 临时指定目标。无效绑定会报错并保留窗口。不要把本机绑定文件、账号或密钥提交到仓库。

## 旧版受管安装

没有指定配置且不存在 `instance.txt` 时，使用当前用户的安装登记。也可显式传入 `-Root "安装根目录"`，按原受管范围启停核心及已安装的本地模型服务。通过 llbot acquire 获取的 LLBot 随受管实例启停，外部独立进程需单独管理。

安装和迁移向导保留供查阅，当前版本暂不维护。请保留完整源码目录，勿单独复制脚本。
