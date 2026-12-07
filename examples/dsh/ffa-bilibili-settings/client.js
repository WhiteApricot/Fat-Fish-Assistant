window.__ModuleLoader__.load({
  id: "ffa-bilibili-settings",
  factory: (require) => {
    const { createElement: h, useEffect, useState } = require("react");
    const endpoint = "/ffa-bilibili/api/settings";
    const auth = "/dsh-bili/api";
    const zone = ["timezone", "时区", "Asia/Taipei"];
    const until = ["expires", "授权到期（ISO 时间，含时区）", ""];
    const start = ["start", "开始时间", "20:30", "time"];
    const stop = ["stop", "结束时间", "22:00", "time"];
    const clock = ["at", "每日时间", "21:00", "time"];
    const topic = ["topic", "兴趣主题", ""];
    const choices = ["channel", "送达渠道", "here", {here:"原私聊",qq:"QQ 私聊",lark:"飞书私聊",
      bilibili_dm:"B 站私信",bilibili_mention:"视频评论 @ 接收者"}];
    const scope = ["scope", "日总结范围", "both", {both:"自动选择",summary:"汇总阅读",highlight:"突出一篇"}];
    const panels = [
      ["mine","主人推荐兴趣",[topic],[["on","启用"],["off","关闭"],["add","添加",["topic"]],["remove","移除",["topic"]]]],
      ["bot","FFA 自身兴趣",[topic],[["on","启用"],["off","关闭"],["add","添加",["topic"]],["remove","移除",["topic"]]]],
      ["interaction","自主互动总闸",[],[["on","开启"],["off","关闭"]]],
      ["schedule","定时探索",[zone,start,stop,until],[["on","保存并启用",["timezone","start","stop","expires"]],["off","关闭"]]],
      ["recommend","每日推荐",[zone,clock,until,choices],[["at","保存并启用",["timezone","at","expires","channel"]],["off","关闭"]]],
      ["policy","自主日总结",[zone,clock,until,scope,["quota","每日额度","1","number"]],
        [["at","保存并授权",["timezone","at","expires","scope","quota"]],["off","撤回授权"]]],
      ["reply-watch","B 站评论监听",[zone,start,stop,until,["targets","已读目标的链接或已有任务（最多 4 个）",""]],
        [["on","保存并授权",["timezone","start","stop","expires","targets"]],["off","关闭"]]],
      ["access","B 站对端授权",[["uid","对端 B 站 UID",""]],
        [["refresh","刷新关系",["uid"]],["grant-read","授权读取",["uid"]],["grant-dm","授权私信",["uid"]],
          ["grant-recommend","授权推荐",["uid"]],["revoke-dm","撤回私信",["uid"]],
          ["revoke-recommend","撤回推荐",["uid"]],["revoke","撤回全部",["uid"]]]],
    ];

    async function api(url, body) {
      const response = await fetch(url, body === undefined ? {} : {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.error || "接口暂不可用");
      return data;
    }

    function BotLogin() {
      const [state, setState] = useState(null);
      const [qr, setQr] = useState(null);
      const [error, setError] = useState("");
      const [busy, setBusy] = useState(false);
      const [credentials, setCredentials] = useState({});
      const load = () => api(auth + "/settings").then(setState).catch(() => setState(null));
      useEffect(() => { void load(); }, []);
      const flow = qr?.id;
      const active = ["waiting", "scanned"].includes(qr?.status);
      useEffect(() => {
        if (!flow || !active) return;
        const timer = setTimeout(async () => {
          try {
            const next = await api(auth + "/auth/qr/poll", {id:flow});
            setQr({...next, id:flow});
            if (next.status === "success") await load();
          } catch (err) { setError(err.message); setQr(null); }
        }, 2000);
        return () => clearTimeout(timer);
      }, [qr]);
      async function login(method, data) {
        setBusy(true); setError("");
        try {
          const result = await api(auth + method, data);
          if (method.endsWith("/start")) setQr(result);
          else { setQr(null); await load(); }
        } catch (err) { setError(err.message); }
        finally { setBusy(false); setCredentials({}); }
      }
      return h("details", {open:true},
        h("summary", null, "Bot 独立登录"),
        h("p", {role:"status"}, state?.account ? "已验证 Bot UID " + state.account.mid
          : state?.credentials?.hasSess ? "已保存独立登录，实际状态由 FFA 核验。"
          : "可扫码登录或手动导入独立 Bot 凭据。此功能复用本机养鱼认证入口。"),
        h("button", {disabled:busy || active, onClick:() => login("/auth/qr/start", {})}, "扫码登录"),
        active ? h("button", {disabled:busy, onClick:() => login("/auth/qr/cancel", {id:flow})}, "取消扫码") : null,
        qr?.image ? h("img", {src:qr.image, alt:"B 站二维码", width:200, height:200}) : null,
        qr?.status === "scanned" ? h("p", null, "请在手机上确认。") : null,
        h("form", {onSubmit:e => {e.preventDefault(); void login("/cookie", credentials);}},
          ...[["sessdata","SESSDATA"],["bili_jct","bili_jct"],["buvid3","buvid3（可选）"]].map(([key,label]) =>
            h("label", {key, style:{display:"block"}}, label,
              h("input", {type:"password", autoComplete:"off", spellCheck:false, required:key !== "buvid3",
                value:credentials[key] || "", onChange:e => setCredentials({...credentials,[key]:e.target.value})}))),
          h("button", {type:"submit", disabled:busy || active}, "验证并保存独立 Cookie")),
        error ? h("p", {role:"alert"}, error) : null);
    }

    function Panel({ panel, statuses, disabled, submit }) {
      const [section, heading, fields, actions] = panel;
      const [values, setValues] = useState(Object.fromEntries(fields.map(([key, , value]) => [key, value])));
      return h("details", {open:["recommend","policy"].includes(section)},
        h("summary", null, heading),
        h("p", {role:"status", style:{whiteSpace:"pre-line"}}, statuses?.[section] || "等待 FFA 回报状态。"),
        ...fields.map(([key, label, , type]) => h("label", {key, style:{display:"block", margin:"4px 0"}},
          label + " ",
          typeof type === "object"
            ? h("select", {value:values[key], onChange:e => setValues({...values,[key]:e.target.value})},
              ...Object.entries(type).map(([value, name]) => h("option", {key:value,value}, name)))
            : h("input", {type:type || "text", value:values[key], onChange:e => setValues({...values,[key]:e.target.value})}))),
        ...actions.map(([action,label,keys=[]]) => h("button", {key:action, disabled, style:{margin:"4px 4px 4px 0"},
          onClick:() => submit(section,action,keys.flatMap(key =>
            key === "targets" ? values[key].trim().split(/[ ,，\n]+/).filter(Boolean) : [values[key].trim()]))}, label)));
    }

    function Settings() {
      const [data, setData] = useState(null);
      const [error, setError] = useState("");
      const [pending, setPending] = useState("");
      async function refresh() {
        try { setData(await api(endpoint)); }
        catch (err) { setError(err.message); }
      }
      useEffect(() => {
        void refresh();
        const timer = setInterval(refresh, 2000);
        return () => clearInterval(timer);
      }, []);
      useEffect(() => {
        if (pending && pending === data?.result?.id) setPending("");
        if (!pending || pending === "sending") return;
        const timer = setTimeout(() => {
          setPending("");
          setError("等待 Core 回执超时。请先刷新确认实际策略。");
        }, 25000);
        return () => clearTimeout(timer);
      }, [pending, data?.result?.id]);
      async function submit(section,action,values) {
        setPending("sending"); setError("");
        try { setPending((await api(endpoint, {section,action,values})).id); }
        catch (err) { setPending(""); setError(err.message); }
      }
      return h("div", {style:{maxWidth:"760px",display:"grid",gap:"12px"}},
        h(BotLogin),
        data?.state?.status?.owner ? h("p", {role:"status"}, data.state.status.owner) : null,
        ...panels.map(panel => h(Panel, {key:panel[0],panel,statuses:data?.state?.status,
          disabled:!!pending || !data?.state || !!data.state.status?.owner,submit})),
        h("details", null, h("summary", null, "本实例能力"),
          ...Object.entries(data?.state?.features || {}).map(([key, enabled]) =>
            h("p", {key}, key + (enabled ? "：已配置" : "：未开启")))),
        pending ? h("p", {role:"status"}, "等待 FFA 执行设置…") : null,
        error || data?.result?.message ? h("p", {role:error ? "alert" : "status"},
          error || data.result.message) : null);
    }

    return {
      inject: ["slots"],
      apply(ctx) {
        ctx.effect(() => ctx.slots.inject("settings.section", () => ctx.slots.register(
          {name:"settings.section",id:"ffa-bilibili-settings",order:7,label:() => "Bilibili"}, Settings),
        "FFA Bilibili: settings section"), "FFA Bilibili: settings section");
      },
    };
  },
});
