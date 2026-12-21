# 小红书探索、推荐与本地总结

主人通过已认证私聊使用以下指令。默认关闭所有定时任务，日程按北京时间整点所在小时执行。各项设置独立，关闭探索后，之前已读且仍公开的笔记仍可用于推荐和总结。要停掉整个小红书模块，使用 `/xhs disable`。

| 操作 | 示例 |
|---|---|
| 设置兴趣 | `/xhs interest mine add 木构` 仅在本地筛选推荐。使用 `/xhs interest bot add 古建筑` 会将该词用于平台搜索。两类均支持 `remove <主题>`、`on` 和 `off`。关闭兴趣过滤后不再按这些词筛选。 |
| 设置探索 | `/xhs explore schedule 12` 指定每天 12 时，`/xhs explore budget 3` 设置连续 24 小时最多尝试 3 篇，`/xhs explore exclude 广告 促销` 设置排除词，`clear` 清空。 |
| 执行与停用 | `/xhs explore run` 单次探索，`/xhs explore on` 开启日程，`/xhs explore off` 停止日程，`/xhs explore status` 查看状态。 |
| 分享 | `/xhs recommend` 从已读公开笔记取得链接和推荐号。用 `/xhs share qq <推荐号>` 分享到自己的 QQ 私聊，也可以选择 `lark` 或 `here`。省略推荐号使用最新未投递的一条。仅可投递一次。 |
| 定时推荐 | `/xhs daily-recommendation on here 18` 每天 18 时向当前私聊发送，或将 `here` 改为 `qq`、`lark`。用 `/xhs daily-recommendation off` 停止。 |
| 生成本地总结 | `/xhs policy schedule 21 3` 每三天 21 时处理最近三天的材料。`/xhs policy on both 30` 按材料数量自动选择摘要或精选，有效期 30 天。也可指定 `summary` 或 `highlight`，省略天数为长期。用 `/xhs policy reconcile` 复核最近一次节选，`/xhs policy off` 停止。 |

在当前平台能力下，总结只保存本地来源索引，按需重新验证并展示原文节选。没有自动公开发布或原图搬运。平台真实 @ 主人和小红书私信渠道未启用。

## 内部边界

- 账号目录的 `explore.sqlite3` 按主体隔离设置版本和最初授权会话、已读证据、推荐号与任务日期。定时发送到 `here` 时保存启用操作的来源会话。每轮调度重新核对原主人和会话授权。日程停机错过窗口不补发。手动和定时共用额度，连续 24 小时最多三条推荐，同一篇只出一个推荐号。
- 共享 `gateway.xhs_read.deep` 的公开笔记验证、视觉观察和阅读记忆接入。推荐只基于已读来源，兴趣词不传给公开创作或记忆检索。再次读取时核对公开性、作者、标题与正文指纹。标题过短、缺少正文等场景可能没有候选。
- 投递复用 `ShareDispatch.observed_messaging_route` 和 `CommunicationRuntime.send`。只给同一身份唯一可核验的私聊投递规范链接及标题。失效或歧义目标停止发送，未知结果不再提交。实例未启用、账号受限或平台要求验证时暂停对应任务。
- 使用 `PYTHONPATH=src` 执行 `python -B -m unittest discover -s tests -p test_xhs_explore.py`。离线传输验证不替代 QQ、飞书真实送达及 Windows、Linux 各自的在线验证。
