window.__ModuleLoader__.load({
  id: "ffa-bilibili-settings",
  factory: (require) => {
    const { createElement: h, useEffect, useRef, useState } = require("react");
    const endpoint = "/ffa-bilibili/api/settings";
    const auth = "/dsh-bili/api";
    async function api(url, body, timeout, refreshHealth=false) {
      const controller = timeout ? new AbortController() : null;
      const timer = controller && setTimeout(() => controller.abort(), timeout);
      try {
        const options = body === undefined ? {} : {
          method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
        };
        if (refreshHealth) options.headers = {"X-FFA-Refresh-Health":"1"};
        if (controller) options.signal = controller.signal;
        const response = await fetch(url, options);
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.ok) throw new Error(data.error || "接口暂不可用");
        return data;
      } catch (err) {
        if (controller?.signal.aborted) {
          throw new Error(body === undefined ? "读取设置超时，页面会自动重试。"
            : "设置请求结果暂未确认，请先核对当前值再操作。");
        }
        throw err;
      } finally {
        if (controller) clearTimeout(timer);
      }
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
        h("p",{className:"fb-muted"},"日常 B 站私信只接收主人的消息，约每 5 分钟查收。其他用户只在 3 分钟绑定期内每 15 秒查收验证消息，绑定成功后尝试发一条私信确认。"),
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
    const explorationQuotaLimit = 12;
    const videosPerRunLimit = 6;
    const display = text => typeof text === "string" ? text
      .replace(/(?<![\w./\\:-])(FFA|DSH)(?![\w/\\-]|\.\w)/g, name=>name==="FFA"?"肥鱼助手":"DeepSeek Harness")
      .replace(/[（(]修订\s*\d+[）)]|修订\s*\d+[，、：]?/g, "")
      .replace(/本轮任务\s+[a-f0-9]{32}[^\n]*/g, "").trim() : "";
    const timeParts = (stamp, zone) => {
      const fields = new Intl.DateTimeFormat("en-CA", {timeZone:zone, year:"numeric", month:"2-digit", day:"2-digit",
        hour:"2-digit", minute:"2-digit", hourCycle:"h23"}).formatToParts(stamp);
      const values = Object.fromEntries(fields.map(({type,value}) => [type,value]));
      return {date:[values.year,values.month,values.day].join("-"), expiryTime:values.hour + ":" + values.minute};
    };


    const styles = [
      ".fb-page{--fb-text:var(--dsw-alias-label-primary,#232735);--fb-muted:var(--dsw-alias-label-secondary,#687185);--fb-line:var(--dsw-alias-border-l2,#d7dce5);--fb-accent:#3655a3;--fb-on-accent:#fff;color:var(--fb-text);max-width:800px;margin:0 auto;padding:12px 8px 32px;font-size:14px;line-height:1.65;letter-spacing:normal}",
      ".fb-head{margin:0 0 22px}.fb-head h2{font-size:23px;line-height:1.2;letter-spacing:normal;margin:0 0 9px}.fb-page p{margin:0}.fb-muted{color:var(--fb-muted);font-size:13px}",
      ".fb-tabs{display:flex;flex-wrap:wrap;gap:4px;border-bottom:1px solid var(--fb-line);margin-bottom:18px}.fb-page button{font:inherit}.fb-tab{background:transparent;border:0;border-radius:6px 6px 0 0;color:var(--fb-muted);padding:8px 13px;cursor:pointer}.fb-tab[aria-current=page]{color:var(--fb-text);font-weight:650;box-shadow:inset 0 -2px var(--fb-accent)}",
      ".fb-stack{display:grid;gap:18px}.fb-stack[hidden]{display:none}.fb-card{min-width:0;border:1px solid var(--fb-line);border-radius:12px;padding:18px}.fb-card h3{font-size:15px;margin:0 0 3px;font-weight:650}.fb-row,.fb-actions,.fb-fields{display:flex;flex-wrap:wrap;align-items:center;gap:9px}.fb-row{justify-content:space-between;gap:12px}.fb-actions,.fb-fields{margin-top:13px}.fb-fields{align-items:flex-end;gap:12px}.fb-field{display:grid;gap:4px;color:var(--fb-muted);font-size:12px;min-width:0}.fb-field>span{white-space:nowrap}",
      ".fb-page :where(input,select,textarea){box-sizing:border-box;padding:6px 8px;border:1px solid var(--fb-line);border-radius:7px;background:transparent;color:var(--fb-text);font:inherit;min-height:32px}.fb-page :where(input,textarea){max-width:100%}.fb-page textarea{resize:vertical;min-height:65px;width:100%}.fb-page select{max-width:100%;cursor:pointer}.fb-page select option{color:var(--fb-text);background:var(--dsw-alias-background-primary,Canvas)}.fb-clock{display:inline-grid;grid-template-columns:4.25rem auto 4.25rem;align-items:center;gap:6px;width:max-content;max-width:100%}.fb-clock select{width:100%;min-width:0;font-variant-numeric:tabular-nums}.fb-wide{width:100%;margin-top:12px}.fb-grow{max-width:100%;flex:1 1 180px}",
      ".fb-btn{border:1px solid var(--fb-line);border-radius:7px;background:transparent;color:var(--fb-text);padding:5px 10px;cursor:pointer}.fb-btn:hover,.fb-tab:hover{background:color-mix(in srgb,var(--fb-accent) 9%,transparent)}.fb-primary{background:var(--fb-accent);border-color:var(--fb-accent);color:var(--fb-on-accent)}.fb-primary:hover{background:color-mix(in srgb,var(--fb-accent) 91%,var(--fb-on-accent))}.fb-page :disabled{opacity:.55;cursor:default}.fb-page :focus-visible{outline:2px solid var(--fb-accent);outline-offset:2px}",
      ".fb-switch{border:0;border-radius:99px;width:38px;height:22px;padding:3px;cursor:pointer;background:color-mix(in srgb,var(--fb-muted) 45%,transparent)}.fb-switch[aria-checked=true]{background:var(--fb-accent)}.fb-knob{display:block;background:var(--fb-on-accent);width:16px;height:16px;border-radius:50%;transition:transform .15s}.fb-switch[aria-checked=true] .fb-knob{transform:translateX(16px)}",
      ".fb-state{font-size:12px;color:var(--fb-muted);white-space:nowrap}.fb-state[data-on=true]{color:var(--fb-text);font-weight:650}.fb-extra{margin-top:12px;color:var(--fb-muted);font-size:13px}.fb-extra summary{cursor:pointer}.fb-note{padding:9px 11px;border-inline-start:2px solid var(--fb-accent);background:color-mix(in srgb,var(--fb-accent) 7%,transparent);white-space:pre-line}.fb-page> .fb-note{margin:0 0 12px}.fb-card .fb-note{margin-top:12px}.fb-chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}.fb-chip{overflow-wrap:anywhere;border:1px solid var(--fb-line);border-radius:99px;padding:2px 8px;font-size:13px}.fb-qr{display:block;margin-top:12px;border-radius:8px}.fb-list{padding-left:20px}",
      ".fb-policy-list{list-style:none;margin:16px 0 0;padding:0;border:1px solid var(--fb-line);border-radius:9px;overflow:hidden}.fb-policy-entry{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 12px}.fb-policy-entry+.fb-policy-entry{border-top:1px solid var(--fb-line)}.fb-policy-entry strong{display:block;font-size:14px;line-height:1.45;overflow-wrap:anywhere}.fb-policy-entry small{display:block;color:var(--fb-muted);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.fb-policy-entry>div{min-width:0}.fb-service-status{margin-top:12px!important;color:var(--fb-muted);font-size:13px}",
      ".fb-authorization{margin-top:18px;padding-top:16px;border-top:1px solid var(--fb-line)}.fb-authorization>.fb-field{width:min(100%,16rem)}.fb-authorization .fb-fields{margin-top:14px}.fb-clock-note{margin-left:4px;font-weight:400;color:var(--fb-muted)}",
      ".fb-health{margin-block:18px 24px}.fb-stack>.fb-health{margin-block-start:0}.fb-platform-picker{display:flex;flex-wrap:wrap;gap:10px 18px;border:0;padding:0;margin:16px 0 0}.fb-platform-picker legend{margin-bottom:8px;color:var(--fb-muted)}.fb-platform-picker label{display:inline-flex;align-items:center;gap:6px}.fb-platform-picker input{accent-color:var(--fb-primary)}.fb-health-list{list-style:none;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,230px),1fr));gap:8px 16px;margin:12px 0 0;padding:0}.fb-health-entry{min-width:0;border-top:1px solid var(--fb-line);padding:9px 0 3px}.fb-health-heading{display:flex;justify-content:space-between;gap:8px;align-items:baseline}.fb-health-name{font-size:14px;overflow-wrap:anywhere}.fb-health-entry .fb-muted{margin-top:3px;overflow-wrap:anywhere}.fb-health-badge{flex:none;padding:1px 7px;border-radius:6px;font-size:12px;border:1px solid var(--fb-line)}.fb-health-badge[data-state=ready]{background:color-mix(in srgb,#2f9467 15%,transparent)}.fb-health-badge[data-state=unavailable],.fb-health-badge[data-state=offline]{background:color-mix(in srgb,#c35454 17%,transparent)}.fb-health-badge[data-state=starting],.fb-health-badge[data-state=degraded]{background:color-mix(in srgb,#bd851d 17%,transparent)}.fb-health-time{margin-top:12px!important}",
      ".fb-review{margin-top:14px;padding-top:12px;border-top:1px solid var(--fb-line);overflow-wrap:anywhere}.fb-review summary{cursor:pointer;font-weight:650}.fb-review-block{margin:12px 0;white-space:pre-line}.fb-review-block ul{margin:4px 0}.fb-review-check{display:flex;gap:8px;align-items:center;margin-top:12px}",
      "@media(max-width:430px){.fb-card{padding:12px}.fb-tab{padding:7px 8px}.fb-fields{gap:10px}.fb-clock{grid-template-columns:3.6rem auto 3.6rem;gap:5px}}",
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
      return h("div",{className:"fb-field"},h("span",null,name,
          hour==="24"?h("small",{className:"fb-clock-note"},"当天结束"):null),
        h("div",{className:"fb-clock"},
          pick(allowEnd ? [...hours,"24"] : hours,hour,
            value=>change(value + ":" + (value==="24"?"00":minute)),
            {"aria-label":name+"的小时"+(allowEnd?"，24 表示当天结束":"")}),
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

    const isExploration = section => section === "schedule" || section === "daily-recommendation";

    function initialSchedule(section, state={}) {
      const zone = state.timezone || localZone;
      const now = Date.now();
      const fallback = timeParts(now + 7 * 86400000, zone);
      const savedExpiry = state.expires && !state.permanent && state.expires * 1000 > now;
      return {zone, permanent:state.permanent===true, mode:state.mode || "at",
        start:state.at || state.starts || (isExploration(section) ? "20:30" : "21:00"),
        stop:state.stops ?? "22:00", channel:Object.hasOwn(channelNames,state.channel) ? state.channel : "here", scope:state.scope || "both",
        allDay:state.starts==="00:00"&&state.stops==="24:00", quota:String(state.quota ?? (section==="daily-recommendation"?2:1)),
        sendQuota:String(state.send_quota ?? 1),
        videosPerRun:String(state.videos_per_run ?? 3), interval:String(state.interval || 1),
        ...(savedExpiry ? timeParts(state.expires * 1000, zone) : {...fallback,expiryTime:"23:59"})};
    }

    function Schedule({section,title,hint,state,outcome,busy,interest,submit}) {
      const [draft,setDraft] = useState(null);
      const [error,setError] = useState("");
      const next = draft || initialSchedule(section,state);
      const change = (key,value) => {setDraft({...next,[key]:value});setError("");};
      const dailyRecommendation = section === "daily-recommendation";
      const canChooseMode = section==="policy";
      const windowed = !canChooseMode || next.mode==="window";
      const exploration = isExploration(section);
      const permitsAllDay=windowed&&exploration;
      const missingTopics = exploration && interest && (!interest.enabled || !interest.topics?.length);
      const perRunConfig = exploration && Object.hasOwn(state || {}, "videos_per_run");
      const explorationHint = section==="schedule"
        ? "请先在「设置 → 聊天」启用肥鱼助手的自主兴趣，并添加至少一个主题。"
        : "请先在「Bilibili → 兴趣」开启「推荐给我的内容」，并添加至少一个可公开搜索的主题。";
      const today = timeParts(Date.now(),next.zone).date;
      async function save(event) {
        event?.preventDefault(); setError("");
        if (missingTopics) return;
        const now = timeParts(Date.now(),next.zone);
        if (!next.permanent && (!next.date || next.date + "T" + next.expiryTime <= now.date + "T" + now.expiryTime)) {
          setError("请选择未来的授权到期时间。");return;
        }
        const start = permitsAllDay && next.allDay ? "00:00" : next.start;
        const stop = permitsAllDay && next.allDay ? "24:00" : next.stop || "24:00";
        if (windowed && start >= stop) {setError("结束时间须晚于开始时间。");return;}
        if (exploration) {
          const rounds=Number(next.quota), perRun=Number(next.videosPerRun);
          if (!Number.isInteger(rounds) || rounds<1 || rounds>explorationQuotaLimit) {
            setError("每日探索次数须为 1 至 "+explorationQuotaLimit+"。");return;
          }
          const minutes = clockValue => Number(clockValue.slice(0,2))*60 + Number(clockValue.slice(3));
          if (minutes(stop)-minutes(start) < rounds*5) {
            setError("每轮探索至少要留五分钟，请把时段拉长一点。");return;
          }
          if (perRunConfig && (!Number.isInteger(perRun) || perRun<1 || perRun>videosPerRunLimit)) {
            setError("每次最多探索的视频数须为 1 至 "+videosPerRunLimit+"。");return;
          }
        }
        if (dailyRecommendation) {
          const quota=Number(next.sendQuota);
          if (!Object.hasOwn(channelNames,next.channel)) {setError("请选择有效的送达方式。");return;}
          if (!/^[0-9]+$/.test(next.sendQuota) || !Number.isSafeInteger(quota) || quota<1) {
            setError("每日最多推荐须为正整数，数值过大时请调小。");return;
          }
        }
        const civil = next.date + "T" + next.expiryTime;
        const expiry = next.permanent ? "permanent" : civil;
        const window = [next.zone,start,stop,expiry];
        const point = [next.zone,next.start,expiry];
        const actions = {
          schedule:["on",[...window,next.quota,...(perRunConfig?[next.videosPerRun]:[])]],
          "daily-recommendation":["on",[...window,next.quota,next.videosPerRun,next.channel,next.sendQuota]],
          policy:windowed?["on",[next.zone,expiry,next.scope,next.quota,next.start,stop]]
                          :["at",[...point,next.scope,next.interval==="1"?next.quota:"1",next.interval]],
        };
        const [action,values] = actions[section];
        if (await submit(section,action,values)) setDraft(null);
      }
      async function setEnabled(enabled) {
        if (enabled) return save();
        setError("");
        if (await submit(section,"off")) setDraft(next);
      }
      const enabled = state?.enabled===true || state?.separate_schedule_active===true;
      return h(Card,{title,hint,action:toggle(title,enabled,busy||!state,setEnabled)},
        state?.separate_schedule_active?h("p",{className:"fb-note"},"你还有单独的探索或推荐日程。保存后使用这张卡的设置，也可以直接关闭。"):null,
        outcome?h("p",{className:"fb-note"},outcome):null,
        missingTopics?h("p",{className:"fb-note"},explorationHint):null,
        perRunConfig?h("p",{className:"fb-extra"},
          "可读取的候选不足时，实际阅读数量可能少于上限。手动探索不占定时次数。"):null,
        h("form",{onSubmit:event=>{
          if (enabled) return save(event);
          event.preventDefault();
        }},
          h("fieldset",{disabled:busy,style:{border:0,margin:0,padding:0,minWidth:0}},
            h("div",{className:"fb-fields"},
              canChooseMode?label("执行方式",pick([["at","每日定点"],["window","每日时段"]],next.mode,
                value=>change("mode",value))):null,
              permitsAllDay?label("允许时段",pick([["custom","指定时段"],["all","全天"]],next.allDay?"all":"custom",
                value=>change("allDay",value==="all"))):null,
              permitsAllDay&&next.allDay?null:clock(windowed?"开始时间":"每日时间",next.start,value=>change("start",value)),
              windowed&&!(permitsAllDay&&next.allDay)?clock("结束时间",next.stop || "24:00",value=>change("stop",value),true):null,
              exploration?label("每日探索次数",h("input",{type:"number",min:1,max:explorationQuotaLimit,step:1,required:true,
                value:next.quota,onChange:e=>change("quota",e.target.value),style:{width:"80px"}})):null,
              perRunConfig?label("每次最多探索的视频数",h("input",{type:"number",min:1,max:videosPerRunLimit,step:1,
                required:true,value:next.videosPerRun,onChange:e=>change("videosPerRun",e.target.value),
                style:{width:"80px"}})):null,
              section==="policy" ? label("内容偏重",pick([["both","按当日内容选择"],["summary","汇总阅读"],
                ["highlight","重点写一篇"]],next.scope,value=>change("scope",value))) : null,
              section==="policy" && !windowed ? label("多久发一次",
                pick(Array.from({length:31},(_,index)=>{
                  const days=index+1;
                  return [String(days),({1:"每天",7:"每周",14:"每两周"})[days]||"每 "+days+" 天"];
                }),next.interval,value=>change("interval",value))) : null,
              section==="policy" && (windowed || next.interval==="1") ? label("发布日最多几篇",h("input",{type:"number",min:1,step:1,required:true,
                value:next.quota,onChange:e=>change("quota",e.target.value),style:{width:"80px"}})) : null),
            dailyRecommendation?h("div",{className:"fb-fields"},
              label("送达方式",pick(Object.entries(channelNames),next.channel,value=>change("channel",value))),
              label("每日最多推荐",h("input",{type:"number",min:1,step:1,
                required:true,value:next.sendQuota,onChange:e=>change("sendQuota",e.target.value),
                style:{width:"80px"}}))):null,
            h("div",{className:"fb-authorization"},
              label("授权有效期",pick([["date","指定到期时间"],["permanent","永久有效"]],
                next.permanent?"permanent":"date",value=>change("permanent",value==="permanent"))),
              next.permanent?null:h("div",{className:"fb-fields"},
                label("授权到期日期",h("input",{type:"date",min:today,required:true,value:next.date,onChange:e=>change("date",e.target.value)})),
                clock("到期时间",next.expiryTime,value=>change("expiryTime",value)))),
            h("details",{className:"fb-extra"},h("summary",null,"时区 · "+next.zone),
              label("日程使用的时区",pick((zones.includes(next.zone)?zones:[next.zone,...zones]).map(zone=>
                [zone,zone===localZone?zone+"（本机）":zone]),next.zone,value=>change("zone",value)),true)),
            error?h("p",{className:"fb-note",role:"alert"},error):null,
            h("div",{className:"fb-actions"},
              enabled&&draft?h("button",{className:"fb-btn fb-primary",type:"submit",
                disabled:missingTopics},"保存更改"):null,
              draft?h("button",{className:"fb-btn",type:"button",onClick:()=>{setDraft(null);setError("");}},"还原"):null))));
    }

    function ReplyPolicy({state, restricted, busy, submit}) {
      const [userQuota,setUserQuota]=useState(null);
      const [strangerQuota,setStrangerQuota]=useState(null);
      const [authors,setAuthors]=useState(null);
      const [error,setError]=useState("");
      const saved=state?.authors || [];
      const supported=Number.isInteger(state?.assistant_user_replies_per_7d) &&
        Number.isInteger(state?.stranger_replies_per_7d);
      const userLimit=userQuota??String(state?.assistant_user_replies_per_7d??100);
      const strangerLimit=strangerQuota??String(state?.stranger_replies_per_7d??state?.quota??3);
      const disabled=busy||!supported;
      return h(Card,{title:"自动回复",hint:"互动开启后约每 5 分钟检查公开 @ 和评论。额度按最近七天计算，设为 0 可关闭对应用户的公开自动回复。"},
        h("ul",{className:"fb-list"},
          h("li",null,h("strong",null,"主人")," · 由已验证的主人身份识别。"),
          h("li",null,h("strong",null,"肥鱼助手用户")," · 机器人已关注的账号，或已验证绑定且目前仍能在 QQ 或飞书使用肥鱼助手的用户。"),
          h("li",null,h("strong",null,"陌生用户")," · 其余用户。仅关注机器人仍属于这一类。")),
        !supported?h("p",{className:"fb-note"},"更新肥鱼助手后可调整这两类回复额度。"):null,
        h("form",{onSubmit:async e=>{
          e.preventDefault();
          if (disabled) return;
          const valid=value=>/^[0-9]+$/.test(value)&&Number.isSafeInteger(Number(value));
          if (!valid(userLimit)||!valid(strangerLimit)) {
            setError("请输入 0 或正整数，数值过大时请调小。");return;
          }
          const ids=restricted?(authors??saved.join("\n")).split(/[\s，,]+/).filter(Boolean):saved;
          if(ids.length>30||new Set(ids).size!==ids.length||ids.some(id=>!/^[1-9]\d{0,23}$/.test(id))){
            setError("请输入不重复的 B 站 UID，最多 30 个。");return;
          }
          setError("");
          if(await submit("reply-policy","save",[strangerLimit,"users="+userLimit,...ids])){
            setUserQuota(null);setStrangerQuota(null);setAuthors(null);
          }
        }},
        h("div",{className:"fb-fields"},
          label("每位肥鱼助手用户七天内最多回复",h("input",{type:"number",min:0,step:1,required:true,disabled,
            value:userLimit,onChange:e=>setUserQuota(e.target.value)})),
          label("每位陌生用户七天内最多回复",h("input",{type:"number",min:0,step:1,required:true,disabled,
            value:strangerLimit,onChange:e=>setStrangerQuota(e.target.value)}))),
        restricted?label("额外允许的作者 UID", h("textarea",{rows:3,disabled,value:authors??saved.join("\n"),
          onChange:e=>setAuthors(e.target.value),placeholder:"一行一个 UID，覆盖该作者全部公开视频和动态"}),true):null,
        error?h("p",{role:"alert",className:"fb-note"},error):null,
        h("div",{className:"fb-actions"},h("button",{type:"submit",className:"fb-btn fb-primary",disabled},"保存"))));
    }

    function PlatformAccess({state,busy,submit}) {
      const [selected,setSelected] = useState("");
      const [id,setId] = useState("");
      const [kind,setKind] = useState("groups");
      const platforms = state?.platforms ?? [];
      const platform = platforms.find(item=>item.key===selected) || platforms[0];
      const entries = platform?.[kind] ?? [];
      const labelName = kind==="groups" ? "群白名单" : "全局账号黑名单";
      async function change(action,identifier) {
        if (!platform || !identifier) return;
        if(await submit("platform-access",action,[platform.key,kind,identifier])) setId("");
      }
      return h(Card,{title:"QQ 与飞书准入",hint:"群白名单管理整个平台的群准入。封禁按统一身份生效，已绑定账号也会受到影响。"},
        !platform?h("p",{className:"fb-note"},"聊天平台尚未就绪。"):h("div",null,
          h("div",{className:"fb-fields"},
            label("平台",pick(platforms.map(item=>[item.key,item.label.split(" · ",1)[0]]),platform.key,setSelected,{disabled:busy})),
            label("名单",pick([["groups","群白名单"],["blocked","账号黑名单"]],kind,setKind,{disabled:busy}))),
          entries.length?h("ul",{className:"fb-policy-list","aria-label":labelName},...entries.map(item=>{
            const entry=typeof item==="string"?{id:item,name:""}:item;
            return h("li",{key:entry.id,className:"fb-policy-entry"},
              h("div",null,h("strong",null,entry.name || (kind==="groups"?"群名未提供":"账号名称未提供")),
                h("small",null,entry.id)),
              h("button",{type:"button",className:"fb-btn",disabled:busy,
                "aria-label":"移除 "+(entry.name || entry.id),onClick:()=>change("remove",entry.id)},"移除"));
          })):h("p",{className:"fb-service-status"},"名单为空。"),
          h("form",{className:"fb-actions",onSubmit:e=>{e.preventDefault();void change("add",id.trim());}},
            h("input",{className:"fb-grow",placeholder:kind==="groups"?"群号或群 ID":"账号 ID",
              value:id,onChange:e=>setId(e.target.value),disabled:busy,maxLength:100}),
            h("button",{className:"fb-btn",disabled:busy||!id.trim()},"添加"),
            h("button",{className:"fb-btn",type:"button",disabled:busy||!id.trim(),
              onClick:()=>change("remove",id.trim())},"移除"))));
    }

    const launchPlatforms=[["qq","QQ"],["lark","飞书"],["bilibili","Bilibili"]];
    function WorkPanel({work,busy,submit}) {
      if (!work) return null;
      return h(Card,{title:"Work APP",hint:work.status,
        action:h("div",{className:"fb-actions"},...[
          ["start","启动本机 Work APP",work.canStart],
          ["stop","关闭后台",work.canStop],
          ["restart","重启后台",work.canRestart]
        ].map(([key,label,allowed])=>h("button",{key,type:"button",className:"fb-btn",
          disabled:busy||!allowed,onClick:()=>submit("chat","work-"+key,[])},label)))},
        ...work.effects.map(({name,label,enabled})=>h("div",{key:name,className:"fb-row"},
          h("span",null,label),toggle(label,enabled,busy,
            flag=>submit("chat",flag?"effects-on":"effects-off",name?[name]:[])))),
        work.effects[0]?.enabled===false?h("p",{className:"fb-muted"},"总开关已关闭，分项设置保留。"):null);
    }
    function PluginReviews({latest, operating}) {
      const [reviews,setReviews]=useState(null);
      const [active,setActive]=useState("");
      const [error,setError]=useState("");
      const [receipt,setReceipt]=useState("");
      const [verified,setVerified]=useState({});
      const [saving,setSaving]=useState(null);
      const [editing,setEditing]=useState(false);
      const [problem,setProblem]=useState("");
      const [targetKey,setTargetKey]=useState("");
      const targets=(reviews||[]).filter(item=>!item.draft_only&&["installed","pending"].includes(item.status));
      const issueKey=item=>item.plugin+"-"+item.sha256;
      const pluginTitle=item=>(item.display_name||item.plugin.replace(/^astrbot[_-](?:plugin[_-])?/i,"").replace(/[_-]+/g," ")||"未命名插件")
        +(item.author?" · "+item.author:"")+(item.status==="pending"?"（待审核）":"（已安装）");
      const scopes={off:"关闭",owner:"仅主人私聊",global:"全局（已获准的私聊和群聊）"};
      const actions={off:"plugin-tools-off",owner:"plugin-tools-on",global:"plugin-tools-global"};
      const currentScope=item=>item.tool_scope??(item.owner_tools?"owner":"off");
      const lock=useRef(false);
      const [outdated,setOutdated]=useState(false);
      const busy=!!active;
      const canAct=!busy&&!outdated&&!operating;
      async function run(action="plugin-reviews", item=null) {
        if (lock.current||(outdated&&action!=="plugin-reviews")) return;
        const values=item ? [item.plugin,item.sha256] : [];
        const feedback=action.startsWith("plugin-feedback");
        if (feedback) {
          if (operating) return;
          if (action==="plugin-feedback") {
            if (!problem.trim()||problem.length>800||(targetKey&&(!item||issueKey(item)!==targetKey))
                ||["active","proposal","source"].includes(item?.feedback?.status)) return;
            if (!item) values.push("","");
            values.push(problem.trim());
          } else {
            const report=item?.feedback;
            if (!report?.id||(action==="plugin-feedback-source"&&report.status!=="source")
                ||(action==="plugin-feedback-apply"&&report.status!=="proposal")) return;
            values.push(report.id);
          }
        }
        if (action==="plugin-dialog-on"||action==="plugin-dialog-off") {
          if (operating||item?.status!=="installed"||item.link_dialog_available!==true
              ||(item.link_dialog_enabled===true)===(action==="plugin-dialog-on")) return;
        }
        if (action.startsWith("plugin-tools-")) {
          const scope=Object.keys(actions).find(key=>actions[key]===action);
          if (!scope||!item||scope===currentScope(item)||item.status!=="installed"||!item.tools?.length
              ||(scope==="global"&&item.tool_scope===undefined)) return;
          setSaving({item,scope});
          if (scope!=="off"&&item.tool_sha256) values.push(item.tool_sha256);
        }
        if (action==="plugin-reject"&&!canReject(item)) return;
        if (action==="plugin-approve"&&(!canApprove(item)||item.source_id)) return;
        const sourceAction=["plugin-adapt","plugin-draft-allow","plugin-draft-deny"].includes(action);
        if (sourceAction) {
          if (!canApprove(item)||!item.source_id) return;
          values.push(item.source_id);
        }
        if (action==="plugin-approve" && item.requires_alias_verification) {
          if (!commandChanges(item) || !verified[item.plugin+item.sha256]) return;
          values.push(item.risk_override?"alias-verified-risk":"alias-verified");
        } else if (action==="plugin-approve"&&item.risk_override) values.push("accept-risk");
        lock.current=true;
        setActive(action); setError(""); setReceipt(""); setVerified({});
        let failure="";
        try {
          if (item||feedback) {
            try {
              const result=await api(endpoint,{section:"host",action,values},feedback?305000:sourceAction||action==="plugin-dialog-on"?205000:action==="plugin-analyze"?115000:35000);
              setReceipt(display(result.message));
              if (action==="plugin-feedback") setProblem("");
            } catch (err) {
              failure=err.message;
            }
          }
          const data=await api(endpoint,{section:"host",action:"plugin-reviews",values:[]},35000);
          if (!Array.isArray(data.reviews)) throw new Error("审核列表不可用，请更新本机设置插件。");
          setReviews(data.reviews);
          setOutdated(false);
          if (failure) setError(failure+" 已重新读取当前状态。");
        } catch (err) {
          setOutdated(true);
          const reason=failure&&failure!==err.message?failure+" "+err.message:err.message;
          setError(reason+(reviews?.length?" 正在显示上次的审核列表，请刷新后再操作。":" 暂时无法读取审核列表，请刷新重试。"));
        } finally {
          setSaving(null);
          lock.current=false;
          setActive("");
        }
      }
      useEffect(()=>{void run();},[latest?.sha256]);
      function lines(title,items,empty) {
        return h("div",{className:"fb-review-block"},h("strong",null,title),
          items.length?h("ul",{className:"fb-list"},...items.map((line,index)=>h("li",{key:index},line))):
            h("p",{className:"fb-muted"},empty));
      }
      function commandChanges(item) {
        if (item.draft_only) return [];
        const changes=item.adaptations.filter(line=>line.includes(" → "));
        if (!item.requires_alias_verification&&!changes.length) return [];
        if (item.requires_alias_verification&&changes.length!==item.adaptations.length) return null;
        const pairs=changes.map(line=>line.split(" → "));
        return pairs.length&&pairs.every(pair=>pair.length===2&&pair.every(name=>name&&!/[\s/]/.test(name)))?pairs:null;
      }
      function canReject(item) {
        return item?.status==="pending"&&item.high_risk===true&&!item.can_revoke;
      }
      function canApprove(item) {
        return item.status==="pending"&&item.can_approve&&(!item.review_level||item.review_level==="confirm");
      }
      const feedbackLabels={
        source:"自动排查未完成",proposal:"适配方案待确认",active:"已启用适配",
        native:"插件本来的行为",conflict:"存在严重冲突",existing:"可用已有方案",uncertain:"还需要更多信息"
      };
      function feedbackPanel(item) {
        const report=item.feedback;
        if (!report) return null;
        const disabled=!canAct;
        const {status,summary,impact,files,tests}=report;
        const ready=status==="proposal";
        const source=status==="source";
        const enabled=status==="active";
        return h("section",{className:"fb-review",key:"issue-"+item.plugin+item.sha256},
          h("strong",null,h("bdi",null,pluginTitle(item)), " · ",feedbackLabels[status]),
          h("p",null,display(summary)),
          impact?h("p",null,display(impact)):null,
          status==="conflict"?h("p",{className:"fb-note"},"建议先不要安装。若已安装，请考虑停用冲突的插件。"):null,
          item.status==="pending"&&(source||ready||enabled)?h("p",{className:"fb-note"},"此插件还在等待安装审核。批准适配不会批准安装，请分别确认。"):null,
          source?lines("排查涉及的文件",files,"没有可供审核的文件。"):null,
          source?h("p",{className:"fb-muted"},"重试会核对所列文件中的相关代码。改变插件行为的方案需要你确认后才生效。"):null,
          tests.length?lines("验证情况",tests,""):null,
          ready?h("p",null,"仅适用于这次审核的版本。你随时可以撤销。"):null,
          h("div",{className:"fb-actions"},
            source&&files.length?h("button",{type:"button",className:"fb-btn",disabled,
              onClick:()=>run("plugin-feedback-source",item)},"重试排查"):null,
            ready?h("button",{type:"button",className:"fb-btn fb-primary",disabled,
              onClick:()=>run("plugin-feedback-apply",item)},"批准并启用此方案"):null,
            h("button",{type:"button",className:"fb-btn",disabled,
              onClick:()=>run("plugin-feedback-dismiss",item)},
              enabled?"撤销此适配":source?"取消排查":ready?"拒绝此方案":"关闭反馈结果")));
      }
      function feedbackForm() {
        if (!targets.length) return null;
        const disabled=!canAct;
        const selected=targets.find(item=>issueKey(item)===targetKey);
        const stale=!!targetKey&&!selected;
        const pending=["active","proposal","source"].includes(selected?.feedback?.status);
        return h("section",{className:"fb-review"},
          h("button",{type:"button",className:"fb-btn","aria-expanded":editing,
            onClick:()=>setEditing(!editing)},editing?"收起问题反馈":"反馈插件问题"),
          editing?h("div",{className:"fb-review-block"},
            label("问题来自哪个插件",pick([
              ["","不确定，请先帮我定位"],
              ...(stale?[[targetKey,"插件版本已变更，请重新选择"]]:[]),
              ...targets.map(item=>[issueKey(item),pluginTitle(item)])
            ],targetKey,setTargetKey,{disabled})),
            label("遇到了什么问题",h("textarea",{value:problem,disabled,maxLength:800,
              placeholder:"说说你做了什么、期待什么、实际发生了什么。请勿粘贴密钥或私人聊天。",
              onChange:e=>setProblem(e.target.value)})),
            h("p",{className:"fb-muted"},targetKey?"只检查所选插件。":"先从市场插件列表中定位可能的原因。",
              "将向 DeepSeek Harness 发送你填写的问题和插件公开说明、功能及指令信息。已有方案无法解决时，会自动分析相关插件的代码片段。不会修改插件源码。"),
            pending?h("p",null,"请先处理下方已有申请或撤销已启用的适配。"):null,
            h("button",{type:"button",className:"fb-btn fb-primary",
              disabled:disabled||stale||pending||!problem.trim(),
              onClick:()=>run("plugin-feedback",selected)},"提交问题并排查")):null);
      }
      function dialogPanel(item,allow) {
        if (item.status!=="installed"||item.link_dialog_available!==true) return null;
        const enabled=item.link_dialog_enabled===true;
        return h("section",{key:"dialog-"+item.plugin,className:"fb-review"},
          h("strong",null,enabled?"链接智能分流已开启":"链接智能分流", " · ", h("bdi",null,item.display_name||"链接解析插件")),
          h("p",null,"开启后，单独发送链接仍由这个插件处理。带着问题发送链接时，由肥鱼助手回答。手动输入插件指令仍然有效。"),
          h("p",{className:"fb-muted"},enabled?
            "撤销后恢复插件原来的链接处理方式，插件会继续运行。":
            "批准后，DeepSeek Harness 会读取插件自动解析链接的函数名、装饰器类型和行为标签，生成分流规则。不会发送源码正文或聊天记录。"),
          h("button",{type:"button",className:enabled?"fb-btn":"fb-btn fb-primary",disabled:!allow,
            onClick:()=>run(enabled?"plugin-dialog-off":"plugin-dialog-on",item)},
          enabled?"撤销智能分流":"批准并开启智能分流"));
      }
      function toolPanel(item,allow) {
        if (item.status!=="installed"||!item.tools?.length) return null;
        const pending=saving?.item===item;
        const scope=pending?saving.scope:currentScope(item);
        const choices=Object.entries(scopes).filter(([k])=>k!=="global"||item.tool_scope!==undefined);
        return h("div",{className:"fb-review-block"},
          lines("插件提供的工具",item.tools,""),
          item.tool_sha256?h("p",{className:"fb-muted"},"工具清单变化后，需要重新授权。"):null,
          label("工具使用范围",pick(choices,scope,value=>{
            if (allow&&Object.hasOwn(actions,value)) return run(actions[value],item);
          },{disabled:!allow})),
          h("p",{className:"fb-muted",role:"status"},pending?"正在保存…":"选择后自动保存。新装插件的已核验工具默认全局可用，调用时可能收到聊天内容。"),
          item.tool_scope!==undefined?h("p",null,"选择全局后，其他用户也可在已获准的会话中触发工具。原有白名单、会话和插件权限仍然有效。"):null);
      }
      function plan(item,pairs) {
        if (item.draft_only) return lines("只申请生成草稿",item.adaptations,"");
        if (!pairs) return h("p",{className:"fb-note",role:"alert"},"无法核对指令改名方案，请刷新审核列表后再决定。");
        const changes=item.adaptations.filter(line=>!line.includes(" → "));
        const adjustment=changes.length?lines(canApprove(item)?"安装后哪些功能会改变":"系统如何处理",changes,""):null;
        if (!pairs.length&&(item.risk_notes?.length||item.guided_advice)) return adjustment;
        if (!pairs.length) return adjustment||h("p",null,"无需更改插件。原有指令和权限保持不变。");
        return h("div",{className:"fb-review-block"},
          h("strong",null,"指令重名，原来的用法不变"),
          ...pairs.map(([oldName,newName])=>
            h("p",{key:oldName},h("code",null,"/"+oldName)," 已经在用。新插件的这条指令自动改为 ",
              h("code",null,"/"+newName),"。")),
          adjustment||h("p",{className:"fb-muted"},"只改上面列出的指令，其他功能仍按插件说明使用。"));
      }
      function effects(item) {
        const messages={
          get_group_list:"可查看机器人所在的群。",get_login_info:"可查看登录账号。",get_stranger_info:"可查看用户资料。",
          get_group_info:"可查看群资料。",get_group_member_list:"可查看群成员列表。",
          session_provider:"可以切换当前会话使用的模型。",
          set_group_card:"可以修改群名片。",
          set_qq_profile:"可以修改 QQ 账号资料。",
          direct_delivery:"可以通过聊天平台直接发送消息。",
          get_forward_msg:"可以查看合并转发中的聊天内容。",
          get_msg:"可以读取之前的消息。",
          get_group_msg_history:"可以查看群聊历史记录。",
          get_group_member_info:"可以查看群成员资料。",
          send_message:"可以发送消息。",
          send_poke:"可以向他人发起戳一戳。",
          persona_write:"可能修改或删除现有人格。请先检查学习范围和自动应用设置。",
          add_job:"可以定时执行操作，请核对执行时间。",
          create_task:"可以在后台运行。",
          service_guard:"独立面板可能与电脑上的其他程序争用同一端口。",
          data_bindings:"插件的使用记录由本机保存在独立数据目录。",
          platform_adapter:"新增一个可选的消息平台，安装时不会自动连接。",
          data_directory:"插件原本会把临时图片放在安装目录。",
          respect_native_name:"沿用你在 AstrBot 中设置的指令名。",
          get_handlers_by_event_type:"可以查看哪些插件正在处理消息。",
          local_set_provider:"可能切换当前使用的模型服务。",
          local_send_message:"可调用插件内部的消息发送功能。",
          add_llm_tools:"可添加模型工具。新安装时已核验的工具默认在获准会话中可用。",
          native_dependency:"需要额外安装系统组件，请确认来源可信。"
        };
        // Older cores only expose the capability in the diagnostic suffix.
        const keys=item.capabilities??item.issues.map(line=>line.match(/\((\w+) × \d+\)$/)?.[1]);
        const notes=new Set();
        for (const key of keys) {
          if (item.risk_notes?.length&&(!Object.hasOwn(messages,key)||(key==="send_message"&&keys.includes("platform_send")))) continue;
          if (key==="get_msg" && keys.includes("get_forward_msg")) continue;
          if (key==="get_forward_msg" && keys.includes("get_msg")) notes.add("可以读取历史消息和合并转发里的聊天内容。");
          else notes.add(Object.hasOwn(messages,key)?messages[key]:"部分操作的影响还不明确，可展开检查详情查看。");
        }
        return notes.size?lines("插件功能提醒",[...notes],""):null;
      }
      function warnings(item) {
        const notes=item.warnings||[];
        if (!notes.length) return null;
        return h("div",{className:"fb-review-block"},
          lines("与现有功能一起使用时，请留意",notes.slice(0,2),""),
          notes.length>2?h("details",null,h("summary",null,"另有 "+(notes.length-2)+" 项提醒"),
            h("ul",{className:"fb-list"},...notes.slice(2).map((note,i)=>h("li",{key:i},note)))):null,
          h("p",{className:"fb-muted"},"根据插件提供的功能判断，是否同时生效取决于实际设置。这些提醒不影响安装。"));
      }
      function explanation(item,pairs) {
        const analysis=display(item.analysis);
        const pending=item.status==="pending";
        const retry=pending&&item.review_level==="notice";
        const approve=canApprove(item);
        const blocked=pending&&!retry&&!approve;
        const guided=item.guided_advice===true&&approve&&!item.draft_only&&pairs
          &&item.impact_summary?.trim()&&item.approval_summary?.trim();
        const steps=display(item.suggestion||"").split(/(?<=[。！？])|；/).map(s=>s.trim()).filter(Boolean);
        const advice=steps.length?lines("DeepSeek Harness 的建议（不会自动执行）",steps,""):null;
        const notes=item.risk_notes||[];
        const risk=notes.length?lines("使用这个插件时请注意",notes,""):null;
        return h("div",null,
          blocked?h("p",{role:"alert"},analysis||"暂时无法安装，请查看检查详情。"):null,
          retry?h("p",null,"无需手动批准，请返回 AstrBot 市场重新安装。"):null,
          approve&&item.high_risk?h("div",{role:"alert",className:"fb-review-block"},
            h("strong",null,"L4 · 已拒绝自动安装，建议不要安装"),
            risk,
            h("p",null,"如果仍要安装，请自行承担插件造成的影响。肥鱼助手无法保证原有功能正常，也不能保证停用插件后能恢复。")):null,
          guided?h("div",{className:"fb-review-block"},
            h("strong",null,"哪些功能可能受影响"),
            h("p",null,display(item.impact_summary)),
            h("strong",null,"批准后会发生什么"),
            h("p",null,display(item.approval_summary)),
            h("p",{className:"fb-muted"},"暂不批准时，不会安装这个版本。现有功能保持原样。")):item.high_risk?null:risk,
          item.review_level==="blocked"?null:plan(item,pairs),
          approve&&item.risk_override?h("p",{role:"alert"},"插件会使用本机账号已有的权限。停用插件无法撤回已发出的消息或恢复已删除的数据。"):null,
          approve&&!guided?h("p",null,item.draft_only?"批准后只生成草稿，插件不会安装。":item.source_id?
            "批准仅适用于当前版本和上面列出的调整。验证通过后自动继续安装。":
            "请确认是否接受上述调整。批准后自动继续安装，暂不批准则保留现状。"):null,
          guided?advice:null,
          warnings(item),
          effects(item),
          h("details",{className:"fb-muted"},h("summary",null,"检查详情"),
            guided?risk:advice,
            !blocked&&analysis&&analysis!==item.impact_summary&&analysis!==item.approval_summary?h("p",null,analysis):null,
            lines("代码中出现的位置数，与实际执行次数无关",item.issues,"未发现需要列出的调用。"),
            lines("权限范围",item.permissions,"未列出额外权限。"),
            h("p",null,"分析会对照肥鱼助手和已安装插件的功能。常规分析和本机图片目录调整不发送源码。需要新方案时会自动检查相关源码片段。改变插件行为的适配需要你确认。")));
      }
      const states={pending:"待审核",approved:"已批准，请刷新查看安装结果",installed:"已安装"};
      return h(Card,{title:"市场插件审核",hint:"已有方案带来的用法变化会直接提醒。需要编写新方案时，先由你确认。",
        action:h("button",{type:"button",className:"fb-btn",disabled:busy,onClick:()=>run()},"刷新审核列表")},
        busy?h("p",{className:"fb-note",role:"status"},active.startsWith("plugin-feedback")?"正在处理插件反馈，可能需要几分钟。":["plugin-adapt","plugin-draft-allow","plugin-dialog-on"].includes(active)?"正在按你批准的范围编写并检查方案，请稍候。":active==="plugin-analyze"?
          "DeepSeek Harness 正在分析，请等待约 90 秒。":active==="plugin-reviews"?"正在读取审核列表…":"正在提交并核对审核结果…"):null,
        receipt?h("p",{className:"fb-note",role:"status"},receipt):null,
        error?h("p",{className:"fb-note",role:"alert"},display(error)):null,
        reviews?.length===0?h("p",{className:"fb-muted"},"暂无需要审核的插件。"):null,
        feedbackForm(),
        ...(reviews||[]).map(feedbackPanel),
        ...(reviews||[]).map(item=>dialogPanel(item,canAct)),
        ...(reviews||[]).map(item=>{
          const {plugin,sha256,status,can_revoke,requires_alias_verification:aliases}=item;
          const can_approve=canApprove(item);
          const pairs=commandChanges(item);
          const allow=canAct;
          const state=status==="pending"&&item.high_risk?"已拒绝自动安装":status==="pending"&&item.review_level?
            ({notice:"可重试安装",confirm:"等待确认",blocked:"暂时无法安装"})[item.review_level]:states[status];
          return h("details",{key:plugin+sha256,className:"fb-review",open:status==="pending"},
            h("summary",null,h("bdi",null,item.display_name||plugin.replace(/^astrbot[_-](?:plugin[_-])?/i,"").replace(/[_-]+/g," ")||"未命名插件"),
              item.author?h("span",{className:"fb-muted"}," · ",h("bdi",null,item.author)):null," · ",state,item.warnings?.length?" · 有使用提醒":null),
            explanation(item,pairs),
            toolPanel(item,allow),
            status==="installed"&&can_revoke?h("p",{className:"fb-note"},
              "先在上方关闭核心。撤销会隔离已安装的插件并保留插件数据，完成后可重新启动核心。"):null,
            canReject(item)?h("p",{className:"fb-note"},
              "拒绝后将清除本次申请和暂存的安装包，不会卸载已安装的插件。以后仍可从市场重新申请。"):null,
            aliases&&pairs&&can_approve?h("label",{className:"fb-review-check"},
              h("input",{type:"checkbox",disabled:!allow,checked:!!verified[plugin+sha256],
                onChange:e=>setVerified({...verified,[plugin+sha256]:e.target.checked})}),
              "我已确认指令确实重名，调整插件自带设置仍无法解决。我已在测试环境中分别和同时运行两个插件，确认指令可用且权限没有扩大。没做过这些检查请勿勾选。"):null,
            h("div",{className:"fb-actions"},
              item.can_analyze?h("button",{type:"button",className:"fb-btn",disabled:!allow,
                onClick:()=>run("plugin-analyze",item)},"用 DeepSeek Harness 分析"):null,
              canReject(item)?h("button",{type:"button",className:"fb-btn fb-primary",disabled:!allow,
                onClick:()=>run("plugin-reject",item)},"拒绝并清除申请"):null,
              can_approve?h("button",{type:"button",className:canReject(item)?"fb-btn":"fb-btn fb-primary",
                disabled:!allow||!pairs||(aliases&&!verified[plugin+sha256]),onClick:()=>run(item.draft_only?"plugin-draft-allow":item.source_id?"plugin-adapt":"plugin-approve",item)},
                item.draft_only?"继续生成旧版申请的草稿":item.source_id?"批准适配并安装":item.risk_override?"我已了解风险，仍要安装":"批准此插件包"):null,
              can_revoke?h("button",{type:"button",className:"fb-btn",disabled:!allow,
                onClick:()=>run(item.draft_only?"plugin-draft-deny":"plugin-revoke",item)},status==="installed"?"撤销并隔离插件":item.source_id?"拒绝本次申请":"撤销批准"):null));
        }));
    }

    function CommandsCard({state,usageMode,busy,submit}) {
      const daily=usageMode==="daily";
      const saved=state?.commands;
      const enabled=daily || (saved?.global ?? state?.features?.naturalcommand)===true;
      const ownerOff=!daily && saved?.owner===false;
      return h(Card,{title:"自然语言指令（全局）",
        hint:daily?"日常模式下始终开启。":"全局开关不改变各私聊和群聊单独保存的设置。",
        action:toggle("全局自然语言指令",enabled,busy||!state||usageMode!=="developer",
          flag=>submit("chat",flag?"commands-on":"commands-off"))},
        ownerOff ? h("div",{className:"fb-note",role:"status"},
          h("strong",null,"主人私聊已单独关闭。"),
          enabled ? h("button",{type:"button",className:"fb-btn",disabled:busy||usageMode!=="developer",
            onClick:()=>submit("chat","owner-commands-on")},"开启主人私聊自然语言指令")
            : "请先开启全局，再单独开启主人私聊。")
        : h("p",{className:"fb-muted"},!state?"正在读取设置…"
          : !enabled?"全局已关闭，主人私聊暂不可用。"
          : daily||saved?.owner===true?"主人私聊已开启。":"主人私聊状态请用 /naturalcommand 核对。"));
    }

    function ChatPanel({values,busy,submit,host,lifecycle,usageMode,pluginReview,ownerReady,qqReady,snowOffline,snowReady,platforms}) {
      const [selected,setSelected]=useState(null);
      const configured=platforms?.configured || [];
      const selection=selected ?? platforms?.enabled ?? [];
      const operating=lifecycle?.state==="running";
      const [persona,setPersona] = useState(null);
      const state=values?.chat;
      const value=persona ?? state?.persona ?? "";
      return h("div",{className:"fb-stack"},
        h(Card,{title:"服务与控制台",hint:"服务启动后，聊天平台需要重新连接。"},
          h("p",{className:"fb-service-status",role:"status"},
            lifecycle?.state==="running"?"正在处理服务操作…":
              lifecycle?.detail==="dashboard_port"?"AstrBot 管理端口不可绑定，请检查本机端口设置。":
              lifecycle?.state==="failed"?"服务操作未完成，请检查实例日志。":
              lifecycle?.detail==="snow_login"&&!qqReady?"肥鱼助手已运行，请在 SnowLuma 管理页连接 QQ。":
              lifecycle?.detailMessage&&!snowReady?lifecycle.detailMessage:
              snowOffline?"SnowLuma 不在运行中。可以单独启动 SnowLuma，或勾选 QQ 后启动。":
              values?.chat?(ownerReady?"肥鱼助手已运行，主人私聊可用。":"肥鱼助手已运行，正在等待主人私聊。"):
              "肥鱼助手尚未就绪或已关闭。"),
          lifecycle?.memoryMessage ? h("p",{className:"fb-muted",role:"status"},lifecycle.memoryMessage) : null,
          h("fieldset",{className:"fb-platform-picker",disabled:operating||!platforms},
            h("legend",null,"随肥鱼助手启动的平台"),
            ...launchPlatforms.map(([key,title])=>h("label",{key},h("input",{type:"checkbox",
              checked:selection.includes(key),disabled:!configured.includes(key),
              onChange:e=>setSelected(e.target.checked?[...selection,key]:selection.filter(id=>id!==key))}),title))),
          h("div",{className:"fb-actions"},
            ...[["start","启动所选"],["restart","重启所选"],["stop","关闭核心"]].map(([action,title])=>
              h("button",{key:action,type:"button",className:"fb-btn",disabled:operating||(!platforms&&action!=="stop"),
                onClick:()=>host(action,action==="stop"?[]:selection)},title))),
          h("div",{className:"fb-actions"},
            ...launchPlatforms.filter(([key])=>configured.includes(key)).map(([key,title])=>
              h("button",{key,type:"button",className:"fb-btn",disabled:operating,onClick:async()=>{
                if(await host("start",[key]))setSelected([key]);
              }},"仅启动 "+title))),
          h("div",{className:"fb-actions"},
            ...[["snowluma-start","后台启动 SnowLuma"],["astrbot","打开 AstrBot 设置"],["snowluma","打开 SnowLuma 设置"]]
              .map(([action,title])=>h("button",{key:action,type:"button",className:"fb-btn",disabled:operating,
                onClick:()=>host(action)},title)))),
        h(PluginReviews,{latest:pluginReview,operating}),
        h(WorkPanel,{work:state?.work,busy,submit}),
        h(PlatformAccess,{state,busy,submit}),
        !state?h("p",{className:"fb-note"},"更新肥鱼助手后，可在这里修改全局聊天设置。"):null,
        h(Card,{title:"聊天时查阅网页",hint:"设置普通聊天能否按需查阅网页。",
          action:toggle("聊天时查阅网页",state?.features?.webresearch===true,busy||!state,flag=>submit("chat",flag?"web-on":"web-off"))}),
        h("div",{style:{display:"grid",gridTemplateColumns:"repeat(auto-fit,minmax(min(100%,290px),1fr))",gap:"12px"}},
          h(CommandsCard,{state,usageMode,busy,submit}),
          h(Card,{title:"开发者模式",hint:"关闭后使用日常模式，精简帮助并始终开启自然语言指令。",
            action:toggle("开发者模式",usageMode==="developer",busy||operating||!usageMode,
              flag=>host(flag?"mode-developer":"mode-daily"))})),
        h(Card,{title:"全局聊天偏好",hint:"适用于所有平台的聊天风格和表达偏好。"},
          h("form",{onSubmit:async e=>{e.preventDefault();if(await submit("chat","persona",[value.trim()]))setPersona(null);}},
            label("聊天偏好",h("textarea",{rows:3,maxLength:300,disabled:busy||!state,value,onChange:e=>setPersona(e.target.value)}),true),
            h("div",{className:"fb-actions"},h("button",{className:"fb-btn fb-primary",disabled:busy||!state||!value.trim()||persona===null},"保存"),
              h("button",{type:"button",className:"fb-btn",disabled:busy||!state||!state.persona,onClick:async()=>{
                if(await submit("chat","persona-reset"))setPersona(null);
              }},"恢复默认")))),
        h(Interest,{section:"bot",title:"肥鱼助手自主兴趣",hint:"在各个平台探索时使用同一套兴趣。",
          state:values?.bot,busy,submit}),
        h(Card,{title:"自主更新兴趣",hint:"从多次成功阅读的公开内容中学习主题。手动移除的主题不会被重新加入。",
          action:toggle("自主更新兴趣",values?.bot?.learning===true,busy||!state,flag=>submit("bot",flag?"learn-on":"learn-off"))}));
    }

    const healthLabels = {
      ready:"正常", starting:"启动中", unavailable:"不可用", degraded:"部分可用", offline:"未连接", unknown:"待确认", disabled:"已停用",
    };

    function HealthPanel({health, title="健康检查", connectionError, loading, reloadRequired, refreshing, refresh}) {
      const entries = Array.isArray(health?.components)
        ? health.components.filter(item=>typeof item?.name==="string" && item.name) : [];
      const checked = Number.isFinite(health?.checked_at) && health.checked_at > 0
        ? new Intl.DateTimeFormat("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit",
            hourCycle:"h23"}).format(new Date(health.checked_at)) : "";
      const unavailable = loading ? "正在读取运行状态…"
        : reloadRequired ? "DeepSeek Harness 仍在运行旧版设置服务。请从托盘退出后重新打开。"
        : "暂时无法读取健康状态，可以刷新重试。";
      return h("div",{className:"fb-health"},
        h(Card,{title,action:h("button",{type:"button",className:"fb-btn",disabled:refreshing,onClick:refresh},
          refreshing?"正在刷新…":"刷新状态")},
          entries.length ? h("ul",{className:"fb-health-list"},...entries.map((item,index)=>{
            const status = Object.hasOwn(healthLabels,item.status) ? item.status : "unknown";
            return h("li",{className:"fb-health-entry",key:item.name+":"+index},
              h("div",{className:"fb-health-heading"},
                h("strong",{className:"fb-health-name"},display(item.name)),
                h("span",{className:"fb-health-badge","data-state":status},healthLabels[status])),
              display(item.detail)?h("p",{className:"fb-muted"},display(item.detail)):null);
          })) : h("p",{className:"fb-service-status",role:"status"},unavailable),
          entries.length && (checked || connectionError) ? h("p",{className:"fb-muted fb-health-time"},
            connectionError ? (checked?"连接中断，显示 "+checked+" 的结果。":"连接中断，显示上次结果。")
              : "检查时间 "+checked) : null));
    }

    function previewSettings(settings, change) {
      if (!settings || !change) return settings;
      const {section, action, values:[value, kind, id]} = change;
      const current = settings[section];
      if (section==="chat" && current) {
        const toggles = {"web-on":["webresearch",true],"web-off":["webresearch",false]};
        if (Object.hasOwn(toggles,action)) {
          const [key, enabled] = toggles[action];
          return {...settings,chat:{...current,features:{...current.features,[key]:enabled}}};
        }
      }
      if ((section==="mine" || section==="bot") && current) {
        if (action==="on" || action==="off") {
          return {...settings,[section]:{...current,enabled:action==="on"}};
        }
        if (action==="learn-on" || action==="learn-off") {
          return {...settings,[section]:{...current,learning:action==="learn-on"}};
        }
        if (action==="add" || action==="remove") {
          const topics = current.topics || [];
          const updated = action==="add" ? [...new Set([...topics,value])] : topics.filter(topic=>topic!==value);
          return {...settings,[section]:{...current,topics:updated}};
        }
      }
      if (section==="interaction" && current) {
        return {...settings,interaction:{...current,mode:action==="on"?"restricted":action}};
      }
      if (section==="platform-access" && settings.chat?.platforms && ["groups","blocked"].includes(kind)) {
        const platforms = settings.chat.platforms.map(platform=>{
          if (platform.key!==value) return platform;
          const entries = platform[kind] || [];
          const key = entry=>typeof entry==="string" ? entry : entry.id;
          if (action==="add" && !entries.some(entry=>key(entry)===id)) {
            return {...platform,[kind]:[...entries,{id,name:""}]};
          }
          if (action==="remove") return {...platform,[kind]:entries.filter(entry=>key(entry)!==id)};
          return platform;
        });
        return {...settings,chat:{...settings.chat,platforms}};
      }
      return settings;
    }

    function settingsConnectionError(current) {
      if (current.state?.status) return "";
      const {action,state} = current.lifecycle || {};
      if (state==="running" && (action==="start" || action==="restart")) {
        return "肥鱼助手正在启动。核心就绪后，页面会自动读取设置。";
      }
      if (state==="running" && action==="stop") {
        return "肥鱼助手正在关闭。核心再次启动后，页面会自动读取设置。";
      }
      const core = current.health?.components?.find(item=>item.name==="肥鱼助手核心");
      if (core?.status==="offline") return "肥鱼助手核心未运行。核心启动后，页面会自动读取设置。";
      if (current.settings_pending) {
        return "肥鱼助手仍有一条设置待处理，当前状态暂不可用。页面会自动刷新，请勿重复保存。";
      }
      if (core?.status==="degraded") return "肥鱼助手进程已运行，核心尚未完全就绪。页面会自动重试。";
      if (core?.status==="ready") return "肥鱼助手核心已就绪，设置状态暂未更新。页面会自动刷新。";
      return "暂时无法确认肥鱼助手核心状态。页面会自动重试。";
    }

    function Settings({chat=false}={}) {
      const [tab,setTab] = useState("account");
      const [data,setData] = useState(null);
      const [error,setError] = useState("");
      const [receipt,setReceipt] = useState("");
      const [connectionError,setConnectionError] = useState("");
      const [pending,setPending] = useState(null);
      const [slowSave,setSlowSave] = useState(false);
      const [refreshing,setRefreshing] = useState(false);
      const [biliDeps,setBiliDeps] = useState(null);
      const sent = useRef(false);
      const request = useRef(null);
      const read = (refreshHost=false) => {
        if (!request.current) {
          request.current=api(endpoint,undefined,7000,refreshHost).then(current=>{
            // Host actions invalidate the probe until the next health refresh.
            setData(previous=>({...current,usageMode:current.usageMode ?? previous?.usageMode}));
            setConnectionError(settingsConnectionError(current));
            return current;
          }).finally(()=>{request.current=null;});
        }
        return request.current;
      };
      async function readBiliDeps() {
        if (chat) return;
        try { setBiliDeps(await api(auth + "/deps",undefined,7000)); }
        catch { setBiliDeps(false); }
      }
      async function refreshHealth() {
        setRefreshing(true);
        try {
          if (request.current) await request.current.catch(()=>null);
          await Promise.all([read(true), readBiliDeps()]);
        }
        catch (err) { setConnectionError(err.message); }
        finally { setRefreshing(false); }
      }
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
        void readBiliDeps();
        return ()=>{mounted=false;clearTimeout(timer);};
      },[]);
      async function submit(section, action, values=[]) {
        if (sent.current) return false;
        sent.current=true;setPending({section,action,values});setError("");setReceipt("");
        const slowTimer = setTimeout(()=>setSlowSave(true),650);
        try {
          const {id}=await api(endpoint,{section,action,values},7000);
          const deadline = Date.now()+24000;
          let delay = 0;
          while (Date.now()<deadline) {
            if (delay) await new Promise(resolve=>setTimeout(resolve,delay));
            const current=await read().catch(()=>null);
            if (current?.result?.id===id) {
              const message=display(current.result.message);
              if (/^用法[：:]/.test(message)) {
                setError("保存失败。请检查日程时间、授权到期日或送达方式。");return false;
              }
              const failed = typeof current.result.applied === "boolean"
                ? !current.result.applied
                : !current.result.ok || /^(?:当前实例未配置|此实例未启用|请提供|没有可用|当前会话授权已变化)/.test(message);
              if (failed) {
                setError(message);return false;
              }
              setReceipt(message);return true;
            }
            delay=delay?Math.min(delay*2,1200):150;
          }
          setError("暂未收到设置回执，请先核对当前值再操作。");
        } catch(err) {setError(err.message);}
        finally {
          clearTimeout(slowTimer);sent.current=false;setPending(null);setSlowSave(false);
        }
        return false;
      }
      const saved=data?.state?.settings;
      const values=previewSettings(saved,pending);
      const snowStatus=data?.health?.components?.find(item=>item.name==="SnowLuma 控制台")?.status;
      const snowOffline=snowStatus==="offline";
      const qqExpected=data?.platforms?.enabled?.includes("qq");
      const readiness=(chat&&snowOffline&&qqExpected ? "SnowLuma 不在运行中，QQ 暂未连接。"
        : display(data?.state?.status?.owner)) || (!values?"正在连接肥鱼助手的设置服务。":"");
      const busy=!!pending || !!connectionError || !!data?.settings_pending || !values;
      const recommendationOutcome=display(data?.state?.status?.["daily-recommendation"] || data?.state?.status?.recommend).split("\n")
        .find(line=>line.startsWith("最近一次："));
      const queued=data?.settings_pending && !pending ? "肥鱼助手正在处理一条设置，页面会自动刷新。" : "";
      const notice=error || connectionError || receipt || slowSave || queued || readiness
        ? h("p",{className:"fb-note",role:error||connectionError?"alert":"status"},
            display(error||connectionError)||(slowSave?"正在保存，请稍候。":receipt||queued||readiness)) : null;
      const biliRows=(biliDeps && Array.isArray(biliDeps.items))
        ? biliDeps.items.filter(item=>typeof item?.name==="string"&&typeof item.ok==="boolean")
            .map(item=>({name:item.name,status:item.ok?"ready":"offline"}))
        : [{name:"BiliWhale 依赖检查",status:"unknown",detail:biliDeps===false?"依赖检查暂不可用。":"正在读取依赖状态。"}];
      const health=chat ? (data?.health ?? data?.state?.health) :
        {...data?.bili_health,components:[...biliRows,...(data?.bili_health?.components||[])]};
      const healthPanel=h(HealthPanel,{health,title:chat?"健康检查":"Bilibili 健康检查",connectionError,loading:!data&&!connectionError,
        reloadRequired:!!data && !data.health && !data.state?.health && !connectionError, refreshing,refresh:refreshHealth});
      if (chat) return h("div",{className:"fb-page"},h("style",null,styles),
        h("header",{className:"fb-head"},h("h2",null,"聊天"),h("p",{className:"fb-muted"},"管理肥鱼助手在各平台共用的聊天设置。")),
        notice,h(ChatPanel,{values,busy,submit,pluginReview:data?.pluginReview,usageMode:pending?.usageMode ?? data?.usageMode,lifecycle:data?.lifecycle,ownerReady:!!data?.state?.status&&!data.state.status.owner,qqReady:data?.health?.components?.some(item=>item.name==="QQ"&&item.status==="ready"),
          platforms:data?.platforms,snowOffline:snowOffline&&qqExpected,snowReady:snowStatus==="ready",host:async (action,values=[])=>{
          const mode=action==="mode-developer"?"developer":action==="mode-daily"?"daily":null;
          if (mode) {
            if (sent.current) return false;
            sent.current=true;
            setPending({section:"host",action,values,usageMode:mode});
          }
          setError("");setReceipt("");
          try {
            const requestAction=["start","restart"].includes(action)?action+"-selected":action;
            const result=await api(endpoint,{section:"host",action:requestAction,values});
            if (mode) {
              if (request.current) await request.current.catch(()=>null);
              setData(previous=>({...previous,usageMode:mode}));
            }
            setReceipt(display(result.message)); return true;
          }
          catch(err) { setError(err.message); return false; }
          finally {
            if (mode) { sent.current=false;setPending(null); }
          }
        }}),healthPanel);
      const tabs=[["account","账号"],["interests","兴趣"],["schedules","日程"],["interaction","互动"]];
      const interactionMode=values?.interaction?.mode || (values?.interaction?.enabled?"restricted":"off");
      return h("div",{className:"fb-page"},
        h("style",null,styles),
        h("header",{className:"fb-head"},h("h2",null,"Bilibili"),h("p",{className:"fb-muted"},"管理肥鱼助手的 B 站账号、兴趣与自动活动。")),
        h("nav",{className:"fb-tabs","aria-label":"Bilibili 设置分类"},...tabs.map(([key,title])=>
          h("button",{className:"fb-tab",key,type:"button","aria-current":tab===key?"page":undefined,
            onClick:()=>{setTab(key);setReceipt("");}},title))),
        notice,
        h("div",{className:"fb-stack",hidden:tab!=="account"},h(BotLogin),tab==="account"?healthPanel:null),
        h("div",{className:"fb-stack",hidden:tab!=="interests"},
          h(Interest,{section:"mine",title:"推荐给我的内容",hint:"这些主题用来给你挑选推荐。开启每日推荐后，可公开的主题也会用于在 B 站找视频。",
            state:values?.mine,busy,submit}),
          h("p",{className:"fb-muted"},"肥鱼助手自己的兴趣可以在「聊天」设置。")),
        h("div",{className:"fb-stack",hidden:tab!=="schedules"},
          h(Schedule,{section:"schedule",title:"自主探索",hint:"按肥鱼助手自己的兴趣，在允许时段随机探索。",
            state:values?.schedule,busy,interest:values?.bot,submit}),
          values?.["daily-recommendation"]
            ? h(Schedule,{section:"daily-recommendation",title:"每日推荐",
                hint:"按你的兴趣探索新视频。符合兴趣且尚未推荐过的视频会立即安排送达。",
                state:values["daily-recommendation"],busy,interest:values?.mine,submit,
                outcome:recommendationOutcome})
            : values?h(Card,{title:"每日推荐",hint:"更新肥鱼助手后，即可设置按兴趣探索并立即推荐。"}):null,
          h(Schedule,{section:"policy",title:"自主日总结",hint:"从本周期的公开阅读中选一篇谈感想。开启后会按授权自动发布。",
            state:values?.policy,busy,submit})),
        h("div",{className:"fb-stack",hidden:tab!=="interaction"},
          h(Card,{title:"互动模式",hint:"完全模式会对读完并生成内容卡的公开视频或动态发表评论，并处理评论区回复。受限模式只在机器人自己和指定作者发布的内容下互动。禁用后仍可聊天、阅读和执行日程。"},
            label("互动范围",pick([["off","禁用模式"],["restricted","受限模式"],["full","完全模式"]],
              interactionMode,
              value=>submit("interaction",value),{disabled:busy}))),
          interactionMode==="off"?null:h(ReplyPolicy,{state:values?.["reply-policy"],
            restricted:interactionMode==="restricted",busy,submit})));
    }

    return {
      inject: ["slots"],
      apply(ctx) {
        ctx.effect(() => ctx.slots.inject("settings.section", () => ctx.slots.register(
          {name:"settings.section",id:"ffa-bilibili-settings",order:7,label:() => "Bilibili"}, Settings),
        "肥鱼助手 Bilibili 设置"), "肥鱼助手 Bilibili 设置");
        ctx.effect(() => ctx.slots.inject("settings.section", () => ctx.slots.register(
          {name:"settings.section",id:"ffa-chat-settings",order:8,label:() => "聊天"}, () => h(Settings,{chat:true})),
        "肥鱼助手聊天设置"), "肥鱼助手聊天设置");
      },
    };
  },
});
