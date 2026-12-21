"""Supported owner-private operations. New commands stay under /xhs."""
GROUPS = {
    "account": "account login|verify|status|logout，登录、核验或清除本机登录态",
    "runtime": "status、capabilities、enable、disable、runtime status|check|install|repair|update|rollback",
    "task": "task list、task show|reconcile|cancel <互动任务号>。已发出的内容不会撤回",
    "read": "search <关键词>、feed、author <用户ID>、next <分页号>、read <分享链接或笔记ID>",
    "deep": "deep <笔记ID>、image <笔记ID> <图号>、comments <笔记ID>",
    "publish": "publish draft <标题> 换行写正文并附图，随后用 publish edit、images、preview、word、import、status、reconcile。确认和取消用 /xhs confirm 或 /xhs cancel",
    "interact": "interact status|off|restricted|full、interact authors <ID>、interact auto reply on|off、block add|remove <ID>",
    "comment": "comment draft <笔记ID> <正文>、comment reply <笔记ID> <评论ID> <正文>、like 或 favorite status|add <笔记ID>",
    "outsource": "outsource status|off|manual|auto，未确认结构化提及能力时不发送",
    "explore": "explore status|run|on|off、interest mine|bot add <主题>、recommend",
    "share": "share here|qq|lark|xhs_dm [推荐号]、daily-recommendation on <渠道> <北京时间小时>|off",
    "policy": "policy schedule <小时> <间隔天数>、policy on summary|highlight|both [有效天数]、policy reconcile|off。当前仅本地预览",
    "chat": "chat status|on|off|mode auto|mode poll|sync|access <账号>",
    "bind": "bind invite <目标ID>、bind link <一次性码>、bind status|cancel|unlink",
    "group": "group list|allow <群ID>|deny <群ID>|mode|memory|summary",
}


def xhs_help(topic=""):
    if topic:
        return "/xhs " + GROUPS.get(topic, "help 查看可用分组")
    return "肥鱼助手 · 小红书（仅主人私聊）\n" + "\n".join("/xhs " + row for row in GROUPS.values())
