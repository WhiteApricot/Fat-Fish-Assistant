# 第三方来源、许可与分发边界

本项目以 AGPL-3.0 提供自有代码和集成补丁。外部依赖、模型、LLBot、QQ 和素材适用各自许可，按各自条款单独获取。

默认表情现为 Dejavu Moe 的 DeepSeek 鲸鱼娘同人动图精选 24 张，安装时从公开固定版本下载，不把图片二进制写入本工程 Git。

|依赖|固定版本与来源|许可与处理|
|---|---|---|
|小红书可选客户端|[xhs-cli-headless 固定版本](https://github.com/kyalpha313/xhs-cli-headless/tree/ffb70f4a9a5a137ef70b7cf14b770b75bb3d8589) · [源码和 wheel 锁](manifests/xhs-runtime.json)|Apache-2.0。按需获取十个 Python 模块、LICENSE 和 NOTICE，第三方 wheel 保留各自元数据。未捆绑上游源码|
|AstrBot|f61a7f42696da6df25dc7a249ec9b8d54ed9da18，[原文](https://github.com/AstrBotDevs/AstrBot/tree/f61a7f42696da6df25dc7a249ec9b8d54ed9da18)|AGPL-3.0；保留必要补丁及修改说明|
|AstrBot WebUI|官方 v4.29.3 发布包，dashboard.json 固定 SHA|AGPL 及内含前端依赖声明；不捆绑，安装时校验并保留原资源|
|LivingMemory|AstrBot 上游插件 2.16.2，[固定版本](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory/tree/2.16.2) · [源码锁](manifests/sources.json)|AGPL-3.0，源码按锁获取并保留许可证及受管补丁记录|
|continuous_message|4a2a52ba90544d1527a72602762ae5ce3ae27dca，[来源](https://github.com/aliveriver/astrbot_plugin_continuous_message)|AGPL-3.0，4 个代码适配文件及 1 处设置提示适配（`fat_fish_management.dependencies.patch_debounce_hint`）|
|meme_manager|5cec301481b8b99682ba2a0021a432656a3a92ec，[来源](https://github.com/anka-afk/astrbot_plugin_meme_manager)|MIT，原版获取；不代表表情素材授权|
|DeepSeek 鲸鱼娘动图（精选 24 张）|DejavuMoe/deepseek_wale_girl，提交 2e471f37d66fcc71274946d91f44da09c44fb7ad；[作者目录](https://github.com/DejavuMoe/deepseek_wale_girl/blob/2e471f37d66fcc71274946d91f44da09c44fb7ad/README.zh-CN.md)|[MIT](https://github.com/DejavuMoe/deepseek_wale_girl/blob/2e471f37d66fcc71274946d91f44da09c44fb7ad/LICENSE)，Copyright (c) 2026 Dejavu Moe；保留原始 GIF、作者 LICENSE 与 SOURCE，逐文件 SHA-256 见 starter-memes.json；非 DeepSeek 官方素材|
|selfreply 判断子集|11be8206a6bb26b9ebeccf301213e2654087d512，[来源](https://github.com/chengzhi-c/astrbot_plugin_self_initiated_reply)|GPL-3.0；运行时只取三份判断文件与 LICENSE，不复制到本仓库|
|Python/包|CPython 3.12.3、默认核心 141 项、完整 Chat 160 项，见 manifests|PSF 及各包独立许可，保留元数据/来源；158 个既有 wheel 与两个固定源码构建|
|shipyard-python-sdk|0.2.4，源码匹配提交 126718566de2d83648637e225c472b9a44e303f9|wheel 原缺许可证；8 文件换行规范化匹配，上游根 Apache-2.0，证据清单保留|
|aiocqhttp/jieba|1.4.4 / 0.42.1，官方 PyPI sdist|MIT；固定哈希及构建工具，生成 wheel 只留本机|
|llama.cpp|b11946，见 assets 清单|代码许可与权重分开，二进制 NOTICE 需按下载版本保留；不捆绑|
|LLBot|[官方发行](https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/tag/v9.0.13)|独立获取 CLI 和插件，遵循各自许可、签名服务及账号平台条款|
|QQ / Node.js|用户通过手机 QQ 完成授权，Node.js 单独安装|分别遵守腾讯 QQ 条款与 Node.js 及随附依赖声明|
|Microsoft runtime|固定官方安装程序，版本与哈希见 assets.json|用户接受条款后仅在缺失时启动官方安装程序；必要的系统确认由用户完成|

AstrBot 同时含 [AGPL LICENSE](https://github.com/AstrBotDevs/AstrBot/blob/f61a7f42696da6df25dc7a249ec9b8d54ed9da18/LICENSE) 与 [EULA](https://github.com/AstrBotDevs/AstrBot/blob/f61a7f42696da6df25dc7a249ec9b8d54ed9da18/EULA.md)。其中用途及不可转让/不可再许可表述的适用关系仍需解释。分发前请核对两份上游文件的适用条件。

BGE 原模型为 MIT，但固定 GGUF 转换条件仍有核实项。固定模型与私人表情、头像及素材不分发。可选安装须审阅外部条件并明确选择。

## 算法和接口参考

- dsh-bili-whale 固定提交 `8b0009f8ce2ebdc421afcb2e727b19ac18912ec6` 用于核对命令、日记和平台回读的输入输出。FFA 自有 Python 适配器独立提供。 [固定上游源码](https://github.com/Alterssss/dsh-bili-whale/tree/8b0009f8ce2ebdc421afcb2e727b19ac18912ec6)

IANA 时区在 Windows 使用锁定的 tzdata 包，许可证据在 manifests/license-evidence.json。
