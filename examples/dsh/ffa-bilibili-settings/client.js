window.__ModuleLoader__.load({
  id: "ffa-bilibili-settings",
  factory: (require) => {
    const { createElement: h, useEffect, useRef, useState } = require("react");
    const endpoint = "/ffa-bilibili/api/settings";
    const auth = "/dsh-bili/api";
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
      const status = state?.account ? "已验证 · UID " + state.account.mid :
        state?.credentials?.hasSess ? "已保存独立登录" : "尚未登录";
      return h(Card,{title:"B 站机器人账号",hint:"肥鱼助手使用这个独立账号。",
        action:h("span",{className:"fb-state","data-on":!!state?.credentials?.hasSess},status)},
        h("div",{className:"fb-actions"}, h("button",{className:"fb-btn fb-primary",disabled:busy||active,
          onClick:()=>login("/auth/qr/start",{})},"扫码登录"),
          active?h("button",{className:"fb-btn",disabled:busy,onClick:()=>login("/auth/qr/cancel",{id:flow})},"取消扫码"):null),
        qr?.image?h("img",{className:"fb-qr",src:qr.image,alt:"B 站登录二维码",width:200,height:200}):null,
        active?h("p",{className:"fb-note",role:"status"},qr.status==="scanned"?"请在手机上确认登录。":"请用哔哩哔哩 App 扫码。"):null,
        error?h("p",{className:"fb-note",role:"alert"},display(error)):null,
        h("details",{className:"fb-extra"},h("summary",null,"手动导入已有登录信息"),
          h("form",{onSubmit:e=>{e.preventDefault();void login("/cookie",credentials);}},
            h("div",{className:"fb-fields"}, ...[["sessdata","SESSDATA"],["bili_jct","bili_jct"],
              ["buvid3","buvid3（可选）"]].map(([key,title])=>h("label",{key,className:"fb-field"},title,
                h("input",{type:"password",autoComplete:"off",spellCheck:false,required:key!=="buvid3",
                  value:credentials[key]||"",onChange:e=>setCredentials({...credentials,[key]:e.target.value})})))),
            h("div",{className:"fb-actions"},h("button",{className:"fb-btn",disabled:busy||active},"验证并保存")))));
    }


    const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    const zones = [...new Set([localZone, "UTC", ...(Intl.supportedValuesOf?.("timeZone") || [])])];
    const hours = Array.from({length: 24}, (_, value) => String(value).padStart(2, "0"));
    const minutes = Array.from({length: 60}, (_, value) => String(value).padStart(2, "0"));
    const channelNames = {here:"原私聊", qq:"QQ 私聊", lark:"飞书私聊", bilibili_dm:"B 站私信",
      bilibili_mention:"视频评论 @ 我"};
    const display = text => typeof text === "string" ? text.replace(/\bFFA\b/g, "肥鱼助手")
      .replace(/[（(]修订\s*\d+[）)]|修订\s*\d+[，、：]?/g, "")
      .replace(/本轮任务\s+[a-f0-9]{32}[^\n]*/g, "").trim() : "";
    const timeParts = (stamp, zone) => {
      const fields = new Intl.DateTimeFormat("en-CA", {timeZone:zone, year:"numeric", month:"2-digit", day:"2-digit",
        hour:"2-digit", minute:"2-digit", hourCycle:"h23"}).formatToParts(stamp);
      const values = Object.fromEntries(fields.map(({type,value}) => [type,value]));
      return {date:[values.year,values.month,values.day].join("-"), expiryTime:values.hour + ":" + values.minute};
    };

    function legacyValues(status) {
      if (!status?.recommend || status.owner) return null;
      const scalar = text => Date.parse(text) / 1000 || undefined;
      const expiration = text => scalar(text.match(/到期\s*(\d{4}-\d\d-\d\dT[^，。\s]+)/)?.[1]);
      const titles = name => {
        const match=(status[name]||"").match(/[（(](开启|关闭)[^）)]*[）)]\s*[：:]\s*(.*?)。?$/);
        return {enabled:match?.[1]==="开启",topics:match?.[2]&&match[2]!=="暂无"?match[2].split("、"):[]};
      };
      const readWindow = (text, zone) => {
        const match = text.match(/(\d\d:\d\d)\s*[–—-]\s*(\d\d:\d\d)/);
        return {enabled:!!match, timezone:zone, starts:match?.[1], stops:match?.[2], expires:expiration(text)};
      };
      const zonePattern = "([A-Za-z][A-Za-z0-9_+/-]*)";
      const explore = status.schedule || "";
      const recommend = status.recommend;
      const policy = status.policy || "";
      const watch = status["reply-watch"] || "";
      const recZone = recommend.match(new RegExp("^主动推荐[：:]\\s*" + zonePattern))?.[1];
      const recAt = recommend.match(/每日 (\d\d:\d\d)，渠道 ([a-z_]+)/);
      const rec = recAt ? {enabled:true,at:recAt[1],channel:recAt[2],timezone:recZone,expires:expiration(recommend)}
        : readWindow(recommend,recZone);
      const modes = policy.match(/范围 (summary|highlight)([、,](?:summary|highlight))?/);
      return {
        mine:titles("mine"), bot:titles("bot"), interaction:{enabled:/[：:]开启/.test(status.interaction || "")},
        schedule:readWindow(explore,explore.match(new RegExp("[（(]" + zonePattern + "[）)]"))?.[1]),
        recommend:rec,
        policy:{...readWindow(policy,policy.match(new RegExp("时区 " + zonePattern))?.[1]),mode:/时段 \d\d:\d\d/.test(policy)?"window":"at",
          scope:modes?.[2]?"both":modes?.[1],quota:Number(policy.match(/每日额度 (\d+)/)?.[1])||1},
        "reply-watch":{...readWindow(watch,watch.match(new RegExp("[：:]\\s*" + zonePattern))?.[1]),
          targets:watch.split("\n").filter(line=>/^https:\/\/www\.bilibili\.com\//.test(line))},
      };
    }

    function expiresWithOffset(value, zone) {
      const goal = Date.parse(value + ":00Z");
      let guess=goal;
      for (let i=0;i<4;i++) {
        const parts=timeParts(guess,zone);
        const delta=goal-Date.parse(parts.date+"T"+parts.expiryTime+":00Z");
        if (delta===0) {
          const offset=(goal-guess)/60000, abs=Math.abs(offset);
          return value+":00"+(offset<0?"-":"+")+
            String(Math.floor(abs/60)).padStart(2,"0")+":"+String(abs%60).padStart(2,"0");
        }
        guess+=delta;
      }
      return null;
    }

    const styles = [
      ".fb-page{--fb-text:var(--dsw-alias-label-primary,#232735);--fb-muted:var(--dsw-alias-label-secondary,#687185);--fb-line:var(--dsw-alias-border-l2,#d7dce5);--fb-accent:var(--dsw-alias-brand-primary,#405dac);color:var(--fb-text);max-width:760px;margin:0 auto;padding:8px 2px 28px;font-size:14px;line-height:1.55}",
      ".fb-head{margin:0 0 22px}.fb-head h2{font-size:23px;line-height:1.2;letter-spacing:-.02em;margin:0 0 8px}.fb-page p{margin:0}.fb-muted{color:var(--fb-muted);font-size:13px}",
      ".fb-tabs{display:flex;flex-wrap:wrap;gap:4px;border-bottom:1px solid var(--fb-line);margin-bottom:18px}.fb-page button{font:inherit}.fb-tab{background:transparent;border:0;border-radius:6px 6px 0 0;color:var(--fb-muted);padding:8px 13px;cursor:pointer}.fb-tab[aria-current=page]{color:var(--fb-accent);font-weight:650;box-shadow:inset 0 -2px var(--fb-accent)}",
      ".fb-stack{display:grid;gap:14px}.fb-stack[hidden]{display:none}.fb-card{min-width:0;border:1px solid var(--fb-line);border-radius:12px;padding:16px}.fb-card h3{font-size:15px;margin:0 0 3px;font-weight:650}.fb-row,.fb-actions,.fb-fields{display:flex;flex-wrap:wrap;align-items:center;gap:9px}.fb-row{justify-content:space-between;gap:12px}.fb-actions,.fb-fields{margin-top:13px}.fb-fields{align-items:flex-end;gap:12px}.fb-field{display:grid;gap:4px;color:var(--fb-muted);font-size:12px;min-width:0}.fb-field>span{white-space:nowrap}",
      ".fb-page :where(input,select,textarea){box-sizing:border-box;padding:6px 8px;border:1px solid var(--fb-line);border-radius:7px;background:transparent;color:var(--fb-text);font:inherit;min-height:32px}.fb-page :where(input,textarea){max-width:100%}.fb-page textarea{resize:vertical;min-height:65px;width:100%}.fb-page select{max-width:100%;cursor:pointer}.fb-page select option{color:var(--fb-text);background:var(--dsw-alias-background-primary,Canvas)}.fb-clock{display:flex;align-items:center;gap:4px}.fb-clock select{min-width:53px}.fb-wide{width:100%;margin-top:12px}.fb-grow{max-width:100%;flex:1 1 180px}",
      ".fb-btn{border:1px solid var(--fb-line);border-radius:7px;background:transparent;color:var(--fb-text);padding:5px 10px;cursor:pointer}.fb-btn:hover,.fb-tab:hover{background:color-mix(in srgb,var(--fb-accent) 9%,transparent)}.fb-primary{background:var(--fb-accent);border-color:var(--fb-accent);color:white}.fb-primary:hover{background:color-mix(in srgb,var(--fb-accent) 88%,black)}.fb-page :disabled{opacity:.55;cursor:default}.fb-page :focus-visible{outline:2px solid var(--fb-accent);outline-offset:2px}",
      ".fb-switch{border:0;border-radius:99px;width:38px;height:22px;padding:3px;cursor:pointer;background:color-mix(in srgb,var(--fb-muted) 45%,transparent)}.fb-switch[aria-checked=true]{background:var(--fb-accent)}.fb-knob{display:block;background:white;width:16px;height:16px;border-radius:50%;transition:transform .15s}.fb-switch[aria-checked=true] .fb-knob{transform:translateX(16px)}",
      ".fb-state{font-size:12px;color:var(--fb-muted);white-space:nowrap}.fb-state[data-on=true]{color:var(--fb-accent);font-weight:650}.fb-extra{margin-top:12px;color:var(--fb-muted);font-size:13px}.fb-extra summary{cursor:pointer}.fb-note{padding:9px 11px;border-inline-start:2px solid var(--fb-accent);background:color-mix(in srgb,var(--fb-accent) 7%,transparent);white-space:pre-line}.fb-page> .fb-note{margin:0 0 12px}.fb-card .fb-note{margin-top:12px}.fb-chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}.fb-chip{overflow-wrap:anywhere;border:1px solid var(--fb-line);border-radius:99px;padding:2px 8px;font-size:13px}.fb-qr{display:block;margin-top:12px;border-radius:8px}.fb-list{padding-left:20px}",
      "@media(max-width:430px){.fb-card{padding:12px}.fb-tab{padding:7px 8px}.fb-fields{gap:8px}}",
    ].join("");

    function label(text, control, wide=false) {
      return h("label", {className:"fb-field" + (wide ? " fb-wide" : "")}, h("span",null,text), control);
    }

    function pick(values, value, change, props={}) {
      return h("select", {...props,value,onChange:e=>change(e.target.value)},
        ...values.map(entry => {
          const [key,title] = Array.isArray(entry) ? entry : [entry,entry];
          return h("option",{key,value:key},title);
        }));
    }

    function clock(name, time, change, allowEnd=false) {
      const [hour, minute] = time.split(":");
      return h("div",{className:"fb-field"},h("span",null,name),
        h("div",{className:"fb-clock"},
          pick(allowEnd ? [...hours,["24","24（当天结束）"]] : hours,hour,
            value=>change(value + ":" + (value==="24"?"00":minute)),{"aria-label":name+"的小时"}),
          h("span",{"aria-hidden":true},":"),
          pick(minutes,minute,value=>change(hour+":"+value),{"aria-label":name+"的分钟",disabled:hour==="24"})));
    }

    function toggle(title, enabled, disabled, change) {
      return h("button",{type:"button",className:"fb-switch",role:"switch","aria-label":title,
        "aria-checked":enabled,disabled,onClick:()=>change(!enabled)},h("span",{className:"fb-knob","aria-hidden":true}));
    }

    function Card({title, hint, action, children}) {
      return h("section",{className:"fb-card"},h("div",{className:"fb-row"},h("div",null,
        h("h3",null,title),hint?h("p",{className:"fb-muted"},hint):null), action),children);
    }

    function Interest({section, title, hint, state, busy, submit}) {
      const [value,set] = useState("");
      const enabled = state?.enabled === true;
      async function add(e) {
        e.preventDefault();
        if (await submit(section,"add",[value.trim()])) set("");
      }
      return h(Card,{title,hint,action:toggle(title,enabled,busy,flag=>submit(section,flag?"on":"off"))},
        state?.topics?.length ? h("div",{className:"fb-chips"},...state.topics.map(topic=>
          h("button",{key:topic,type:"button",className:"fb-btn fb-chip",disabled:busy,title:"移除 "+topic,
            "aria-label":"移除 "+topic,onClick:()=>submit(section,"remove",[topic])},topic," ×"))) : null,
        h("form",{className:"fb-actions",onSubmit:add},
          h("input",{className:"fb-grow","aria-label":title+"的主题",placeholder:"例如：科技、动画",maxLength:80,
            disabled:busy,value,onChange:e=>set(e.target.value)}),
          h("button",{className:"fb-btn",disabled:busy || !value.trim()},"添加主题")));
    }

    const schedules = [
      ["schedule","定时探索","每日在选定时段探索，使用自己的兴趣选题。"],
      ["recommend","每日推荐","按你的兴趣，从已经读过的内容中挑选，每天最多一条。"],
      ["policy","自主日总结","使用当天的公开阅读素材写一条带感想的动态。开启后会按授权自动发布。"],
      ["reply-watch","评论区自动回复","只关注所选内容，由当前获准用户提及后按授权回复。"],
    ];

    function initialSchedule(section, state={}) {
      const zone = state.timezone || localZone;
      const fallback = timeParts(Date.now() + 7 * 86400000, zone);
      return {zone, mode:section==="recommend"&&state.starts&&!state.at ? "window" : state.mode || "at",
        start:state.at || state.starts || (section==="schedule"||section==="reply-watch" ? "20:30" : "21:00"),
        stop:state.stops ?? "22:00", channel:state.channel || "here", scope:state.scope || "both",
        quota:String(state.quota || 1), targets:(state.targets || []).join("\n"),
        ...(state.expires ? timeParts(state.expires * 1000, zone) : {...fallback,expiryTime:"23:59"})};
    }

    function Schedule({section,title,hint,state,outcome,busy,legacy,submit}) {
      const [draft,setDraft] = useState(null);
      const [error,setError] = useState("");
      const next = draft || initialSchedule(section,state);
      const change = (key,value) => {setDraft({...next,[key]:value});setError("");};
      const canChooseMode = section==="recommend" || section==="policy";
      const windowed = !canChooseMode || next.mode==="window";
      const legacyWindow = legacy && canChooseMode && windowed;
      const missingExpiry = legacy && state?.enabled && !state.expires;
      const today = timeParts(Date.now(),next.zone).date;
      async function save(event) {
        event.preventDefault(); setError("");
        if (legacyWindow) return;
        const now = timeParts(Date.now(),next.zone);
        if (!next.date || next.date + "T" + next.expiryTime <= now.date + "T" + now.expiryTime) {
          setError("请选择未来的授权到期时间。");return;
        }
        const stop = next.stop || "24:00";
        if (windowed && next.start >= stop) {setError("结束时间须晚于开始时间。");return;}
        const civil = next.date + "T" + next.expiryTime;
        const expiry = legacy ? expiresWithOffset(civil,next.zone) : civil;
        if (!expiry) {setError("此时区在所选日期没有这个时刻，请选择其他时间。");return;}
        const window = [next.zone,next.start,stop,expiry];
        const point = [next.zone,next.start,expiry];
        const targets = next.targets.trim().split(/[\s，,]+/).filter(Boolean);
        if (section==="reply-watch" && (!targets.length || targets.length>4)) {
          setError("请填写 1 至 4 个 B 站视频或动态链接。");return;
        }
        const actions = {
          schedule:["on",window], "reply-watch":["on",[...window,...targets]],
          recommend:windowed?["on",window]:["at",[...point,next.channel]],
          policy:windowed?["on",[next.zone,expiry,next.scope,next.quota,next.start,stop]]
                          :["at",[...point,next.scope,next.quota]],
        };
        const [action,values] = actions[section];
        if (await submit(section,action,values)) setDraft(null);
      }
      return h(Card,{title,hint,action:h("span",{className:"fb-state","data-on":state?.enabled===true},
        state?.enabled?"已开启":state?.expires?"已到期":"已关闭")},
        outcome?h("p",{className:"fb-note"},outcome):null,
        legacyWindow?h("p",{className:"fb-note"},"现有时段会保留。若要在此页重新设置，请选择每日定点。"):null,
        missingExpiry?h("p",{className:"fb-note"},"现有到期日暂无法显示。保存更改时请重新选择。"):null,
        h("form",{onSubmit:save},
          h("fieldset",{disabled:busy,style:{border:0,margin:0,padding:0,minWidth:0}},
            h("div",{className:"fb-fields"},
              canChooseMode?label("执行方式",pick([["at","每日定点"],["window","每日时段"]],next.mode,
                value=>{setDraft({...next,mode:value,channel:value==="window"?"here":next.channel});setError("");})):null,
              clock(windowed?"开始时间":"每日时间",next.start,value=>change("start",value)),
              windowed?clock("结束时间",next.stop || "24:00",value=>change("stop",value),section==="policy"):null,
              section==="recommend" ? label("送达方式",pick(Object.entries(channelNames),next.channel,
                value=>change("channel",value),{disabled:windowed})) : null,
              section==="policy" ? label("内容偏重",pick([["both","按当日内容选择"],["summary","汇总阅读"],
                ["highlight","重点写一篇"]],next.scope,value=>change("scope",value))) : null,
              section==="policy" ? label("每天最多几篇",h("input",{type:"number",min:1,step:1,required:true,
                value:next.quota,onChange:e=>change("quota",e.target.value),style:{width:"80px"}})) : null),
            section==="reply-watch" ? label("要关注的视频或动态链接",h("textarea",{rows:2,value:next.targets,
              placeholder:"一行一个 B 站链接，例如 https://www.bilibili.com/video/…",onChange:e=>change("targets",e.target.value)}),true):null,
            h("div",{className:"fb-fields"},
              label("授权到期日期",h("input",{type:"date",min:today,required:true,value:next.date,onChange:e=>change("date",e.target.value)})),
              clock("到期时间",next.expiryTime,value=>change("expiryTime",value))),
            h("details",{className:"fb-extra"},h("summary",null,"时区 · "+next.zone),
              label("日程使用的时区",pick((zones.includes(next.zone)?zones:[next.zone,...zones]).map(zone=>
                [zone,zone===localZone?zone+"（本机）":zone]),next.zone,value=>change("zone",value)),true)),
            error?h("p",{className:"fb-note",role:"alert"},error):null,
            h("div",{className:"fb-actions"},
              h("button",{className:"fb-btn fb-primary",type:"submit",disabled:legacyWindow},state?.enabled?"保存更改":"保存并开启"),
              state?.enabled?h("button",{className:"fb-btn",type:"button",onClick:async()=>{
                if(await submit(section,"off"))setDraft(null);
              }},"关闭"):null,
              draft?h("button",{className:"fb-btn",type:"button",onClick:()=>{setDraft(null);setError("");}},"还原"):null))));
    }

    function Access({busy,submit}) {
      const [uid,set] = useState("");
      const [action,choose] = useState("refresh");
      const choices = [["refresh","检查关系"],["grant-read","允许读取"],["grant-dm","允许私信"],
        ["grant-recommend","允许接收推荐"],["revoke-dm","关闭私信"],["revoke-recommend","停止推荐"],["revoke","撤回全部授权"]];
      return h(Card,{title:"联系人权限",hint:"仅在需要手动管理某个 B 站联系人时使用。"},
        h("form",{className:"fb-fields",onSubmit:e=>{e.preventDefault();void submit("access",action,[uid.trim()]);}},
          label("联系人 B 站 UID",h("input",{inputMode:"numeric",value:uid,onChange:e=>set(e.target.value),disabled:busy})),
          label("权限操作",pick(choices,action,choose,{disabled:busy})),
          h("button",{className:"fb-btn",disabled:busy||!/^\d+$/.test(uid.trim())},"应用")));
    }

    function Settings() {
      const [tab,setTab] = useState("account");
      const [data,setData] = useState(null);
      const [error,setError] = useState("");
      const [receipt,setReceipt] = useState("");
      const [connectionError,setConnectionError] = useState("");
      const [pending,setPending] = useState(false);
      const sent = useRef(false);
      const read = async () => {
        const current=await api(endpoint);
        setData(current);setConnectionError("");
        return current;
      };
      useEffect(() => {
        let mounted=true;
        let timer;
        async function poll() {
          if (!mounted) return;
          try { if (!sent.current) await read(); }
          catch (err) { if (mounted) setConnectionError(err.message); }
          if (mounted) timer=setTimeout(poll,2500);
        }
        void poll();
        return ()=>{mounted=false;clearTimeout(timer);};
      },[]);
      async function submit(section, action, values=[]) {
        if (sent.current) return false;
        sent.current=true;setPending(true);setError("");setReceipt("");
        try {
          const {id}=await api(endpoint,{section,action,values});
          for (let tries=0;tries<12;tries++) {
            await new Promise(resolve=>setTimeout(resolve,2000));
            const current=await read();
            if (current.result?.id===id) {
              const message=display(current.result.message);
              if (/^用法[：:]/.test(message)) {
                setError(section === "reply-watch" ? "保存失败。请检查公开链接、授权日期和互动设置。"
                  : "保存失败。请检查日程时间、授权到期日或送达方式。");return false;
              }
              if (!current.result.ok || /^当前实例未配置|^此实例未启用|^请提供/.test(message)) {
                setError(message);return false;
              }
              setReceipt(message);return true;
            }
          }
          setError("暂未收到设置回执，请先核对当前值再操作。");
        } catch(err) {setError(err.message);}
        finally {sent.current=false;setPending(false);}
        return false;
      }
      const values=data?.state?.settings || legacyValues(data?.state?.status);
      const legacy=!!values && !data.state.settings;
      const readiness=display(data?.state?.status?.owner) || (!values?"正在连接肥鱼助手的设置服务。":"");
      const busy=pending || !!connectionError || !values || !!data?.state?.status?.owner;
      const recommendationOutcome=display(data?.state?.status?.recommend).split("\n")
        .find(line=>line.startsWith("最近一次："));
      const tabs=[["account","账号"],["interests","兴趣"],["schedules","日程"],["interaction","互动"]];
      return h("div",{className:"fb-page"},
        h("style",null,styles),
        h("header",{className:"fb-head"},h("h2",null,"Bilibili"),h("p",{className:"fb-muted"},"管理肥鱼助手的 B 站账号、兴趣与自动活动。")),
        h("nav",{className:"fb-tabs","aria-label":"Bilibili 设置分类"},...tabs.map(([key,title])=>
          h("button",{className:"fb-tab",key,type:"button","aria-current":tab===key?"page":undefined,
            disabled:pending,onClick:()=>{setTab(key);setReceipt("");}},title))),
        error || connectionError || receipt || pending || readiness
          ? h("p",{className:"fb-note",role:error||connectionError?"alert":"status"},
              display(error||connectionError)||(pending?"正在保存…":receipt||readiness)) : null,
        h("div",{className:"fb-stack",hidden:tab!=="account"},h(BotLogin)),
        h("div",{className:"fb-stack",hidden:tab!=="interests"},
          h(Interest,{section:"mine",title:"推荐给我的内容",hint:"你喜欢的主题只用于给你选内容。",
            state:values?.mine,busy,submit}),
          h(Interest,{section:"bot",title:"肥鱼助手想探索的内容",hint:"用于挑选它自己想阅读的内容。",
            state:values?.bot,busy,submit})),
        h("div",{className:"fb-stack",hidden:tab!=="schedules"},...schedules.slice(0,3).map(([section,title,hint])=>
          h(Schedule,{key:section,section,title,hint,state:values?.[section],busy,legacy,submit,
            outcome:section==="recommend"?recommendationOutcome:undefined}))),
        h("div",{className:"fb-stack",hidden:tab!=="interaction"},
          h(Card,{title:"允许自主互动",hint:"适用于已授权的评论、回复、点赞和收藏。",
            action:toggle("允许自主互动",values?.interaction?.enabled===true,busy,value=>submit("interaction",value?"on":"off"))}),
          h(Schedule,{section:schedules[3][0],title:schedules[3][1],hint:schedules[3][2],
            state:values?.["reply-watch"],busy,legacy,submit}), h(Access,{busy,submit})));
    }

    return {
      inject: ["slots"],
      apply(ctx) {
        ctx.effect(() => ctx.slots.inject("settings.section", () => ctx.slots.register(
          {name:"settings.section",id:"ffa-bilibili-settings",order:7,label:() => "Bilibili"}, Settings),
        "肥鱼助手 Bilibili 设置"), "肥鱼助手 Bilibili 设置");
      },
    };
  },
});
