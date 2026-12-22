# 小红书指令

在已认证的主人私聊中，可以直接使用小红书阅读、搜索、发现、互动、发布与聊天同步功能。部署和运维细节见[部署说明](../developer/XHS_CONTENT.md)。

## 从主人私聊开始

1. 按[可选运行环境](../XHS_RUNTIME.md)为本机安装组件。使用 `/xhs runtime check` 核验组件，使用 `/xhs status` 看当前状态。
2. 在已认证的主人私聊中输入 `/xhs account login`，只用预期的机器人账号扫码。不要分享二维码。用 `/xhs account verify` 验证当前账号。手机显示同意后，仍以肥鱼助手核实的账号为准。
3. 授权成功后才可尝试下列功能。输入 `/xhs help` 查看菜单。使用 `/xhs disable` 停止新请求，`/xhs enable` 恢复，`/xhs account logout` 清除本机登录文件。已提交的操作仍需对账。
4. 维护前停用小红书。使用 `/xhs runtime install`、`/xhs runtime check`、`/xhs runtime repair`、`/xhs runtime update` 或 `/xhs runtime rollback`。托管环境请使用部署侧脚本。更新只使用当前发布包锁定的版本。

## 阅读与分享

在已认证的主人私聊直接转发单个小红书笔记卡片或分享链接，肥鱼助手会像平时聊天一样概括内容、给出评价并回应提问；之后可以直接追问图片细节（例如「第 2 张图写了啥」）或「更多评论」。

| 目的 | 指令 |
|---|---|
| 找笔记 | `/xhs search 天坛`、`/xhs feed`、`/xhs author <作者ID>`、`/xhs next` |
| 看正文和评论 | `/xhs read <链接>`、`/xhs comments <链接> [页数]` |
| 进一步理解 | `/xhs deep <链接>`、`/xhs image <链接> 2` |
| 选择兴趣 | `/xhs interest bot add 古建筑`、`/xhs interest mine add 园林` |
| 单次探索与推荐 | `/xhs explore run`、`/xhs recommend`、`/xhs share here <推荐号>` |
| 查看周期性摘要 | `/xhs policy reconcile`，目前只生成本地预览 |
| 私信与群聊 | `/xhs chat status`、`/xhs chat sync`、`/xhs bind status`、`/xhs group list` |

搜索、首页推荐与作者列表每页显示 8 条候选，展示标题、作者用户名与链接，直接发送 `/xhs next` 即可翻页。输入 `/xhs help` 查看分类菜单，输入 `/xhs <类别> help` 或 `/help xhs <类别>` 查看该类别详细用法。

读图按原图顺序，自动深读最多尝试前三张。只有独立核验公开的正文和公开图片可送入阅读模型。遇到无法观察的图像会说明覆盖范围。评论仅代表已核实的部分。分页号限制在当前账号、主人和会话，有效期 30 分钟。

[探索与分享设置](../developer/XHS_EXPLORATION.md)列出了定时规则和渠道。主人兴趣用于本地筛选，机器人兴趣可以作为搜索词发送给平台。[阅读记忆](../MEMORY.md)允许不联想，跨平台共享需单独配置。

## 发布与互动

- 参见[图文草稿、预览与确认](../XHS_PUBLICATION.md)。当前接口无法提交 AI 和原创声明，涉及这些声明时保留草稿。请如实标记。不要通过取消必要的声明来尝试发布。
- `/xhs interact status` 查看权限。互动默认关闭。`/xhs comment candidates` 查看候选。评论、回复、点赞和收藏使用各自命令给出的预览码确认，具体见[互动约束](../developer/XHS_INTERACTION.md)。
- `/xhs task list` 查看待核验互动，`/xhs task show <任务号>` 查状态，`/xhs task reconcile <任务号>` 重新回读。结果未知时不要重发。发布任务另用 `/xhs publish status` 或 `/xhs publish reconcile`。
- 「赛博外包」需要原生提及证据和已确认的点点身份，缺少任一条件时不会发问。普通文本中的 @ 不算真实提及。私信和群聊未接入。
