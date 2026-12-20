(window.fishPanel || window.__ModuleLoader__).load({
  id: "ffa-bilibili-settings",
  factory: (require) => {
    const { createElement: h, useEffect, useRef, useState } = require("react");
    const endpoint = "/ffa-bilibili/api/settings";
    const drafts=new WeakMap();
    let revision;
    const viewId=window.crypto?.randomUUID?.().replaceAll("-","");
    const auth = "/dsh-bili/api";
    async function api(url, body, timeout, refreshHealth=false) {
      const controller = timeout ? new AbortController() : null;
      const timer = controller && setTimeout(() => controller.abort(), timeout);
      try {
        const options = body === undefined ? {} : {
          method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
        };
        if (refreshHealth) options.headers = {"X-FFA-Refresh-Health":"1"};
        const dsh=!window.fishPanel && url===endpoint;
        const card=dsh && body && window.document?.activeElement?.closest(".fb-card");
        if (dsh && viewId) {
          options.headers={...options.headers,"x-ffa-view":viewId};
          if (body && revision) options.headers["If-Match"]=drafts.get(card)??revision;
        }
        if (controller) options.signal = controller.signal;
        const response = await (window.fishPanel?.request || fetch)(url, options);
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.ok) throw new Error(data.error || "接口暂不可用");
        if (dsh && !body) revision=data.revision;
        if (card && body.action!=="plugin-reviews") drafts.delete(card);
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
      ".fb-page :where(input,select,textarea){box-sizing:border-box;padding:6px 8px;border:1px solid var(--fb-line);border-radius:7px;background:transparent;color:var(--fb-text);font:inherit;min-height:32px}.fb-page :where(input,textarea){max-width:100%}.fb-page textarea{resize:vertical;min-height:65px;width:100%}.fb-page select{max-width:100%;cursor:pointer}.fb-page select option{color:var(--fb-text);background:var(--fb-paper)}.fb-clock{display:inline-grid;grid-template-columns:4.25rem auto 4.25rem;align-items:center;gap:6px;width:max-content;max-width:100%}.fb-clock select{width:100%;min-width:0;font-variant-numeric:tabular-nums}.fb-wide{width:100%;margin-top:12px}.fb-grow{max-width:100%;flex:1 1 180px}",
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

    function Card({title, hint, action, children,kind}) {
      return h("section",{className:"fb-card","data-kind":kind},h("div",{className:"fb-row fb-card-head"},h("div",null,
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
        ? "请先在「肥鱼助手 → 聊天与指令」启用肥鱼助手的自主兴趣，并添加至少一个主题。"
        : "请先在「肥鱼助手 → 兴趣偏好」开启「推荐给我的内容」，并添加至少一个可公开搜索的主题。";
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

    function TaskQueue({work,busy,submit}) {
      const [filter,setFilter]=useState("all");
      const [query,setQuery]=useState("");
      const labels={pending_submit:"待提交",submitted:"已提交",queued:"排队中",running:"执行中",waiting_input:"等待输入",waiting_approval:"等待审批",
        paused:"已暂停",cancelling:"取消中",outcome_unknown:"结果待核对",rejected:"已拒绝",succeeded:"已完成",failed:"失败",
        cancelled:"已取消",expired:"已过期",interrupted:"已中断"};
      const names={"device.status":"设备状态","screen.list":"屏幕列表","screen.capture":"截图","file.list":"目录列表",
        "file.find":"查找文件","file.get":"取回文件","file.stat":"文件详情","file.put":"接收文件","script.run":"执行脚本",
        "agent.run":"委托任务","workspace.apply":"应用工作区修改","effect.play":"播放彩蛋","project.lookup":"查找项目","agent.models":"模型列表"};
      const completed=["rejected","succeeded","failed","cancelled","expired","interrupted"];
      const tasks=work?.tasks;
      const rows=(tasks||[]).filter(item=>(filter==="all"||completed.includes(item.state)===(filter==="history")) &&
        [item.id,item.action,names[item.action],item.platform,item.platform==="qq"?"QQ":"飞书",labels[item.state]].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
      return h(Card,{title:"工作任务",hint:"仅展示主人私聊的最近任务。附件、审批与补充输入留在原会话。"},
        !tasks?h("p",{className:"fb-service-status"},"暂无任务连接。可在原会话使用 /work tasks 核对。"):
        h("div",null,h("div",{className:"fb-actions"},
          pick([["all","全部任务"],["active","进行中"],["history","历史记录"]],filter,setFilter,{"aria-label":"任务筛选"}),
          h("input",{type:"search",className:"fb-grow","aria-label":"查找任务",placeholder:"按任务号、类型或状态查找",value:query,onChange:e=>setQuery(e.target.value)})),
          rows.length?h("ul",{className:"fb-policy-list"},...rows.map(item=>
            h("li",{className:"fb-policy-entry",key:item.id},
              h("div",null,h("strong",null,(item.platform==="qq"?"QQ":"飞书")+" · "+(names[item.action]||item.action)),
                h("small",null,item.id),h("small",null,new Date(item.created*1000).toLocaleString("zh-CN"))),
              h("div",{className:"fb-task-state"},h("span",null,labels[item.state]||"待确认"),
                item.canCancel?h("button",{type:"button",className:"fb-btn",disabled:busy,onClick:()=>{
                  if (window.confirm("请求停止任务 "+item.id+"？已经执行的操作无法自动撤销。")) submit("task","cancel",[item.id]);
                }},"请求取消"):null)))):h("p",{className:"fb-service-status"},tasks.length?"没有匹配的任务。":"暂无主人私聊任务。")));
    }

    function GroupPreferences({state,usageMode,busy,submit}) {
      const groups=(state?.platforms||[]).flatMap(platform=>(platform.groups||[]).map(row=>{
        const item=typeof row==="string"?{id:row}:row;
        const title=platform.label.split(" · ",1)[0]+" · "+(item.name?item.name+" · ":"")+item.id;
        return {...item,platform,title,key:JSON.stringify([platform.key,item.id])};
      }));
      const [key,setKey]=useState(groups[0]?.key||"");
      const [draft,setDraft]=useState(null);
      const group=groups.find(row=>row.key===key);
      const disabled=busy||!group?.editable;
      const change=(action,value)=>submit("group",action,[group.platform.key,group.id,value]);
      async function trust(flag) {
        const value=flag?"on":"off";
        if (disabled || !await change("trust-review",value)) return;
        const detail=flag?"设为受信任群后，群成员可修改本群设置。启用电脑共享时，成员还可请求将截图发到群里。":"取消信任后，群白名单与回复模式保持不变。";
        const accepted=window.confirm(group.title+"\n"+detail+"\n请在 90 秒内确认。");
        await change(accepted?"trust-confirm":"trust-cancel",value);
      }
      const hint=groups.length?"仅修改选中群的设置。切换群聊会丢弃未保存的冷却时间。":"请先在群白名单添加 QQ 群或飞书群。";
      return h(Card,{title:"群聊偏好",hint},
        groups.length>0?label("选择白名单群聊",pick([...(group?[]:[["","请选择群聊"]]),...groups.map(row=>[row.key,row.title])],
          group?.key||"",next=>{setKey(next);setDraft(null);},{disabled:busy}),true):null,
        !group?null:!group.editable||!group.mode?h("p",{className:"fb-note"},"当前群仅可查看。请在此平台核对主人绑定和群授权。"):
        h("div",{className:"fb-pref"},
          label("回复模式",pick([["mention","仅被提及时"],["smart","智能参与"],...(group.mode==="open"?[["open","开放模式"]]:[])],
            group.mode,value=>change("mode",value),{disabled,"aria-label":"回复模式"})),
          h("form",{className:"fb-row",onSubmit:async e=>{
            e.preventDefault();
            if (draft!==null && await change("cooldown",draft)) setDraft(null);
          }},label("插话冷却（秒）",h("input",{type:"number",min:30,max:1800,required:true,step:1,disabled,
            value:draft??group.cooldown,onChange:e=>setDraft(e.target.value)})),
            h("button",{className:"fb-btn",disabled:disabled||draft===null},"保存冷却时间")),
          ...[["web","允许群聊联网",!state.features?.webresearch],["sources","展示群聊检索来源",false],
            ["commands","群聊自然语言指令",usageMode!=="developer"||!state.commands?.global]].map(([field,text,locked])=>
            h("div",{key:field,className:"fb-row"},text,toggle(text,field==="commands"&&usageMode==="daily"||group[field]===true,
              disabled||locked,flag=>change(field,flag?"on":"off")))),
          usageMode==="daily"||!state.commands?.global?h("p",{className:"fb-muted"},usageMode==="daily"?
            "日常模式下自然语言指令始终开启。":"请先在聊天设置中开启全局自然语言指令。"):null,
          typeof group.trusted==="boolean"?h("div",{className:"fb-row"},"受信任群聊",
            toggle("受信任群聊",group.trusted,disabled,trust)):
            h("p",{className:"fb-muted"},"仅支持为已授权的 QQ 群设置信任。")));
    }

    function MemoryTools({busy,submit}) {
      const [term,setTerm]=useState("");
      const [kind,setKind]=useState("search");
      const [answer,setAnswer]=useState("");
      const [edit,setEdit]=useState(null);
      const [text,setText]=useState("");
      const clear=()=>{setAnswer("");setText("");setEdit(null);};
      const run=(action,values=[])=>{
        clear();
        return submit("memory",action,values,message=>setAnswer(message));
      };
      return h(Card,{title:"主人私聊记忆",hint:"检索范围为本实例的主人私聊。切换页面会清空查询结果，群记忆仍在原群管理。"},
        h("div",{className:"fb-actions"},
          ...[["status","查看状态"],["on","开启记忆"],["off","暂停记忆"]].map(([action,name])=>
            h("button",{type:"button",key:action,className:"fb-btn",disabled:busy,onClick:()=>run(action)},name))),
        h("form",{className:"fb-actions",onSubmit:e=>{e.preventDefault();if(term.trim())run(kind,[term.trim()]);}},
          pick([["search","个人记忆"],["cards","内容卡"]],kind,v=>{clear();setKind(v);},{disabled:busy,"aria-label":"检索范围"}),
          h("input",{className:"fb-grow",type:"search","aria-label":"检索关键词",placeholder:"输入关键词",disabled:busy,
            maxLength:150,value:term,onChange:e=>{clear();setTerm(e.target.value);}}),
          h("button",{className:"fb-btn fb-primary",disabled:busy||!term.trim()},"检索")),
        answer?h("div",{className:"fb-answer","aria-live":"polite"},
          ...answer.split("\n").map((line,i)=>{
            const row=line.match(/^([a-f0-9]{24}) · (.*?) · (.*)$/);
            if (!row) return h("p",{key:i},line);
            return h("div",{className:"fb-record",key:row[1]},
              h("div",{className:"fb-row"},h("small",null,row[2]),kind==="search"?h("button",{type:"button",className:"fb-btn",disabled:busy,
                onClick:()=>{setEdit(row[1]);setText(row[3]);}},"更正"):null),
              edit!==row[1]?h("p",null,row[3]):h("form",{onSubmit:e=>{
                e.preventDefault();
                if (text.trim()&&window.confirm("将用新内容更正这条主人记忆。确定保存？")) run("update",[edit,text.trim()]);
              }},label("更正内容",h("textarea",{maxLength:150,required:true,value:text,onChange:e=>setText(e.target.value)}),true),
                h("div",{className:"fb-actions"},h("button",{className:"fb-btn fb-primary",disabled:busy||!text.trim()||text.length>150},"保存更正"),
                  h("button",{type:"button",className:"fb-btn",onClick:()=>{setEdit(null);setText("");}},"取消"))));
          }),h("button",{type:"button",className:"fb-btn",onClick:clear},"清空显示")):null);
    }
    function Inventory({info,review}) {
      if (!info) return null;
      const capacity=(available,total)=>Number.isFinite(available)&&total>0
        ? (available/2**30).toFixed(1)+" / "+(total/2**30).toFixed(1)+" GiB":"待确认";
      const r=info.resources;
      return h(Card,{title:"实例资源",kind:"resources"},
        ...[["默认模型",info.provider||"未指定"],["插件目录",info.pluginCount==null?"待确认":info.pluginCount+" 个"],
          ["可用内存",capacity(r?.memoryAvailable,r?.memoryTotal)],["可用磁盘",capacity(r?.diskFree,r?.diskTotal)]].map(([name,value])=>
          h("div",{className:"fb-row fb-record",key:name},name,h("strong",null,value))),
        review?.plugin?h("p",{className:"fb-note"},"有插件待审核，请在插件中心核对。"):null);
    }

    function ConnectGuide({state,platforms,host,operating,status,desktop}) {
      const [key,select]=useState("qq");
      const platform={qq:"QQ",lark:"飞书",bilibili:"Bilibili"}[key];
      const ready=status?.components?.find(row=>row.name===platform);
      const configured=platforms?.configured?.includes(key);
      const instructions={
        qq:["在 Lucky Lillia Bot 的 NTQQ 协议页选择独立协议，用机器人账号扫码登录。","在 AstrBot 消息平台核对 OneBot 实例与连接地址。","在运行总览中选择 QQ，启动后核对 QQ 连接与账号状态。"],
        lark:["在飞书开放平台创建企业自建应用，添加机器人能力。","在 AstrBot 消息平台登记飞书应用，选择 socket 长连接。在开放平台订阅 im.message.receive_v1 并发布版本。","核对飞书实例 ID 与机器人 open_id，登记到通信配置。启动飞书后检查长连接。"],
        bilibili:["在「账号与连接」通过受信任的授权入口登录 B 站机器人。","在已有主人私聊发送 /invite bili 本人UID，用该账号私信机器人 /link 邀请码。","核对账号和互动权限，再选择需要开启的日程。"],
      };
      return h(Card,{title:"接入向导",hint:"先配置机器人，再在对应平台完成主人身份验证。"},
        h("div",{className:"fb-row fb-record"},pick([["qq","QQ"],["lark","飞书"],["bilibili","Bilibili"]],key,select,{"aria-label":"接入平台"}),
          h("span",null,configured===false?"未配置":healthLabels[ready?.status]||"待确认")),
        h("ol",{className:"fb-list"},...instructions[key].map((text,i)=>h("li",{key:i},text))),
        desktop&&key!=="bilibili"?h("div",{className:"fb-actions"},
          key==="qq"?h("button",{type:"button",className:"fb-btn",disabled:operating,onClick:()=>host("llbot")},"打开 LLBot 设置"):null,
          h("button",{type:"button",className:"fb-btn",disabled:operating,onClick:()=>host("astrbot")},"打开 AstrBot 设置")):null);
    }

    function Maintenance({info,host,locked,alias,refresh}) {
      const [model,setModel]=useState(null);
      const [pending,setPending]=useState("");
      if (!info) return h(Card,{title:"实例维护",hint:"等待本机控制程序报告状态。未配置宿主控制时无法进行离线维护。",
        action:h("button",{type:"button",className:"fb-btn",onClick:refresh},"刷新状态")});
      const disabled=!!pending||locked||!info.editable;
      const providers=info.providers||[];
      const selected=model??info.provider??"";
      const run=async(action,values,question)=>{
        if (disabled || (question&&!window.confirm("实例「"+alias+"」\n"+question))) return;
        setPending(action);
        try {
          if (await host(action,[info.revision,...values])) setModel(null);
          await refresh();
        } finally { setPending(""); }
      };
      const button=(name,action,question,blocked=false,values=[])=>h("button",{type:"button",className:"fb-btn",
        disabled:disabled||blocked,onClick:()=>run(action,values,question)},pending===action?"正在处理…":name);
      return h("div",{className:"fb-stack"},
        h(Card,{title:"发行版本",hint:info.release||"暂未识别当前版本",
          action:h("button",{type:"button",className:"fb-btn",disabled:!!pending,onClick:refresh},"刷新状态")},
          h("p",{className:"fb-service-status",role:"status"},pending?"正在执行维护操作，请等待结果。":
            info.editable?"核心已停止，可以修改配置或验证恢复点。":"请在「运行总览」正常关闭核心，再刷新状态。"),
          h("div",{className:"fb-actions"},
            button("应用已登记版本","release-upgrade","将切换到预先登记的发行版本。请先验证备份，切换后需重新启动核心。",!info.upgrade),
            button("回滚到上一版","release-rollback","将切换回上一个发行版本，实例数据不会随版本一同回退。确定继续？",!info.rollback)),
          h("p",{className:"fb-service-status"},"切换版本需要有效恢复点及对应的发行记录。")),
        h(Card,{title:"模型与回复",hint:"只能选择本机已启用的聊天模型。凭据由 AstrBot 管理，重新启动核心后生效。"},
          h("div",{className:"fb-fields"},
            label("默认模型",pick([["","请选择已启用的模型"],...providers.map(id=>[id,id])],selected,setModel,
              {disabled:disabled||!providers.length})),
            button("保存模型","model-select","将默认聊天模型切换为「"+selected+"」。可重新选择原模型恢复。",!providers.includes(selected)||selected===info.provider,[selected])),
          !providers.length?h("p",{className:"fb-service-status"},"暂未发现已启用的聊天模型。"):null,
          h("div",{className:"fb-row fb-record"},"AstrBot 原生分段回复",
            toggle("AstrBot 原生分段回复",info.segmented===true,disabled||typeof info.segmented!=="boolean",
              flag=>run(flag?"segments-on":"segments-off",[])))),
        h(Card,{title:"备份与恢复验证",hint:"在本机创建停机备份。验证时恢复到隔离目录，现用实例保持不变。",
          action:button("创建备份","backup-create","备份可能包含身份和私有数据，将保存在受保护的本机目录。确定继续？")},
          info.snapshots?.length?h("ul",{className:"fb-policy-list"},...info.snapshots.map(row=>
            h("li",{className:"fb-policy-entry",key:row.id},h("div",null,h("strong",null,row.id),
              h("small",null,row.verified?"已验证":"待验证")),button("验证恢复","backup-verify","将临时恢复备份「"+row.id+"」并验证完整性，完成后清理临时副本。",false,[row.id])))):
            h("p",{className:"fb-service-status"},"暂无本机恢复点。")),
        h(Card,{title:"运行诊断",hint:"仅显示经过筛选的本机诊断信息。"},
          ...(info.diagnostics?.length?info.diagnostics:["目前没有诊断记录。"]).map((line,index)=>h("p",{className:"fb-record",key:index},line))));
    }

    function PlatformAccess({state,usageMode,busy,submit}) {
      const [selected,setSelected] = useState("");
      const [id,setId] = useState("");
      const [kind,setKind] = useState("groups");
      const platforms = state?.platforms ?? [];
      const platform = platforms.find(item=>item.key===selected) || platforms[0];
      const entries = platform?.[kind] ?? [];
      const labelName = kind==="groups" ? "群白名单" : "全局账号黑名单";
      async function change(action,identifier) {
        if (!platform || !identifier) return;
        if (kind==="blocked" && action==="add" && !window.confirm(
          "将账号 "+identifier+" 加入全局黑名单会影响同一身份的已绑定账号。可在此移除封禁，确定继续？")) return;
        if(await submit("platform-access",action,[platform.key,kind,identifier])) setId("");
      }
      return h("div",{className:"fb-stack"},
        h(Card,{title:"主人与平台身份",hint:"仅展示平台绑定状态。验证码和邀请只在原私聊使用。"},
          ...platforms.map(row=>h("div",{className:"fb-row fb-record",key:row.key},row.label,
            h("strong",null,row.ownerBound?"主人已绑定":row.ownerAccounts>1?"多个绑定，请核对":"未核实绑定"))),
          h("details",{className:"fb-extra"},h("summary",null,"如何绑定与解除账号"),
            h("p",null,"新实例在私聊发送 /owner，按提示验证。跨平台绑定时，在保留身份的账号发送 /invite，在目标私聊发送 /link 邀请码。"),
            h("p",null,"解除绑定时，在原账号发送 /unlink qq、/unlink lark 或 /unlink bili，核对范围后确认。"))),
        h(Card,{title:"QQ 与飞书准入",hint:"群白名单管理整个平台的群准入。封禁按统一身份生效，已绑定账号也会受到影响。"},
        !platform?h("p",{className:"fb-note"},"聊天平台尚未就绪。"):h("div",null,
          h("div",{className:"fb-fields"},
            label("平台",pick(platforms.map(item=>[item.key,item.label.split(" · ",1)[0]]),platform.key,next=>{setSelected(next);setId("");},{disabled:busy})),
            label("名单",pick([["groups","群白名单"],["blocked","账号黑名单"]],kind,next=>{setKind(next);setId("");},{disabled:busy}))),
          entries.length?h("ul",{className:"fb-policy-list","aria-label":labelName},...entries.map(item=>{
            const entry=typeof item==="string"?{id:item,name:""}:item;
            return h("li",{key:entry.id,className:"fb-policy-entry"},
              h("div",null,h("strong",null,entry.name || (kind==="groups"?"群名未提供":"账号名称未提供")),
                h("small",null,entry.id)),
              h("button",{type:"button",className:"fb-btn",disabled:busy,
                "aria-label":"移除 "+(entry.name || entry.id),onClick:()=>change("remove",entry.id)},"移除"));
          })):h("p",{className:"fb-service-status"},"名单为空。"),
          h("form",{className:"fb-actions fb-admit",onSubmit:e=>{e.preventDefault();void change("add",id.trim());}},
            h("input",{className:"fb-grow",placeholder:kind==="groups"?"群号或群 ID":"账号 ID",
              "aria-label":kind==="groups"?"群号或群 ID":"账号 ID",value:id,onChange:e=>setId(e.target.value),disabled:busy,maxLength:100}),
            h("button",{className:"fb-btn",disabled:busy||!id.trim()},"添加"),
            h("button",{className:"fb-btn",type:"button",disabled:busy||!id.trim(),
              onClick:()=>change("remove",id.trim())},"移除")))),
        h(GroupPreferences,{state,usageMode,busy,submit}));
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
      const [filter,setFilter]=useState("all");
      const [query,setQuery]=useState("");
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
      const catalog=reviews||[];
      const filtered=catalog.filter(item=>(filter==="all"||item.status===filter)
        && (pluginTitle(item)+" "+item.plugin).toLowerCase().includes(query.trim().toLowerCase()));
      return h(Card,{title:"市场插件审核",kind:"catalog",
        action:h("button",{type:"button",className:"fb-btn",disabled:busy,onClick:()=>run()},"刷新审核列表")},
        busy?h("p",{className:"fb-note",role:"status"},active.startsWith("plugin-feedback")?"正在处理插件反馈，可能需要几分钟。":["plugin-adapt","plugin-draft-allow","plugin-dialog-on"].includes(active)?"正在按你批准的范围编写并检查方案，请稍候。":active==="plugin-analyze"?
          "DeepSeek Harness 正在分析，请等待约 90 秒。":active==="plugin-reviews"?"正在读取审核列表…":"正在提交并核对审核结果…"):null,
        receipt?h("p",{className:"fb-note",role:"status"},receipt):null,
        error?h("p",{className:"fb-note",role:"alert"},display(error)):null,
        h("div",{className:"fb-catalog-bar"},
          h("div",{className:"fb-filters"},...[["all","全部"],["pending","待审核"],["approved","已批准"],["installed","已安装"]].map(([key,name])=>
            h("button",{key,type:"button","aria-pressed":filter===key,onClick:()=>setFilter(key)},name,
              h("span",null,catalog.filter(item=>key==="all"||item.status===key).length)))),
          h("input",{type:"search","aria-label":"搜索插件",placeholder:"搜索插件或作者",value:query,onChange:e=>setQuery(e.target.value)})),
        reviews&&!filtered.length?h("div",{className:"fb-empty"},
          h("strong",null,catalog.length?"没有匹配的插件":"暂无需要审核的插件"),
          h("p",{className:"fb-muted"},catalog.length?"更换筛选条件或搜索词。":"从 AstrBot 市场申请安装后，可在这里检查权限和使用提醒。")):null,
        feedbackForm(),
        h("div",{className:"fb-gallery"},...filtered.map(item=>{
          const {plugin,sha256,status,can_revoke,requires_alias_verification:aliases}=item;
          const can_approve=canApprove(item);
          const pairs=commandChanges(item);
          const allow=canAct;
          const state=status==="pending"&&item.high_risk?"已拒绝自动安装":status==="pending"&&item.review_level?
            ({notice:"可重试安装",confirm:"等待确认",blocked:"暂时无法安装"})[item.review_level]:states[status];
          const name=display(item.display_name||plugin.replace(/^astrbot[_-](?:plugin[_-])?/i,"").replace(/[_-]+/g," "))||"未命名插件";
          return h("details",{key:plugin+sha256,className:"fb-tile","data-status":status},
            h("summary",null,
              h("span",{className:"fb-monogram","aria-hidden":true},Array.from(name)[0].toUpperCase()),
              h("span",{className:"fb-tile-name"},h("bdi",null,name),h("small",null,display(item.author)||"作者未提供")),
              h("span",{className:"fb-chevron","aria-hidden":true},"⌄"),
              h("span",{className:"fb-tile-status"},state||"待核对",item.warnings?.length?" · 有使用提醒":null)),
            feedbackPanel(item),dialogPanel(item,canAct),
            explanation(item,pairs),
            toolPanel(item,allow),
            status==="installed"&&can_revoke?h("p",{className:"fb-note"},
              "先在运行总览关闭核心。撤销会隔离已安装的插件并保留插件数据，完成后可重新启动核心。"):null,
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
        })));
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

    function ChatPanel({tab,panel,health,maintenance,refresh,hostPending,values,busy,submit,host,lifecycle,usageMode,pluginReview,ownerReady,qqReady,llbotOffline,qqExpected,llbotReady,platforms}) {
      const [selected,setSelected]=useState(null);
      const configured=platforms?.configured || [];
      const selection=selected ?? platforms?.enabled ?? [];
      const operating=hostPending||lifecycle?.state==="running";
      const [persona,setPersona] = useState(null);
      const state=values?.chat;
      const value=persona ?? state?.persona ?? "";
      return h("div",{className:"fb-stack"},
        tab==="overview"&&panel&&!panel.capabilities?.lifecycle?h("p",{className:"fb-note"},"当前实例没有配置启停入口。"):
        tab==="overview"&&(!panel?.systemd||panel.capabilities?.platforms)?h(Card,{title:"核心服务",kind:"control"},
          h("p",{className:"fb-service-status",role:"status"},
            lifecycle?.state==="running"?"正在处理服务操作…":
              lifecycle?.detail==="dashboard_port"?"AstrBot 管理端口不可绑定，请检查本机端口设置。":
              lifecycle?.state==="failed"?"服务操作未完成，请检查实例日志。":
              lifecycle?.detail==="llbot_login"&&!qqReady?"肥鱼助手已运行，请在 LLBot 管理页连接 QQ。":
              lifecycle?.detailMessage&&!llbotReady?lifecycle.detailMessage:
              llbotOffline&&qqExpected?"QQ 尚未连接，请检查 LLBot 设置。":
              panel?.awaitingOwner?"核心已运行，正在等待主人身份核验。":
              values?.chat?(ownerReady?"肥鱼助手已运行，主人私聊可用。":"肥鱼助手已运行，正在等待主人私聊。"):
              "肥鱼助手尚未就绪或已关闭。"),
          lifecycle?.memoryMessage ? h("p",{className:"fb-muted",role:"status"},lifecycle.memoryMessage) : null,
          h("fieldset",{className:"fb-platform-picker",disabled:operating||!platforms},
            h("legend",null,"启动时连接"),
            ...launchPlatforms.map(([key,title])=>h("label",{key},h("input",{type:"checkbox",
              checked:selection.includes(key),disabled:!configured.includes(key),
              onChange:e=>setSelected(e.target.checked?[...selection,key]:selection.filter(id=>id!==key))}),title))),
          h("div",{className:"fb-actions"},
            ...[["start","启动所选"],["restart","重启所选"],["stop","关闭核心"]].map(([action,title])=>
              h("button",{key:action,type:"button",className:action==="start"?"fb-btn fb-primary":"fb-btn",disabled:operating||(!platforms&&action!=="stop"),
                onClick:()=>host(action,action==="stop"?[]:selection)},title))),
          configured.length?h("details",{className:"fb-extra"},h("summary",null,"单独启动一个平台"),h("div",{className:"fb-actions"},
            ...launchPlatforms.filter(([key])=>configured.includes(key)).map(([key,title])=>
              h("button",{key,type:"button",className:"fb-btn",disabled:operating,onClick:async()=>{
                if(await host("start",[key]))setSelected([key]);
              }},"仅启动 "+title)))):null,
          !panel?.systemd&&h("div",{className:"fb-console"},
            h("button",{type:"button",className:"fb-btn",disabled:operating,onClick:()=>host("astrbot")},"打开 AstrBot 设置"))):tab==="overview"?h(Card,{title:"核心服务",hint:"仅控制已登记的 Linux 用户服务。"},
          h("div",{className:"fb-actions"},...[["start","启动"],["restart","重启"],["stop","停止"]].map(([key,text])=>
            h("button",{type:"button",className:key==="start"?"fb-btn fb-primary":"fb-btn",key,onClick:()=>host(key)},text)))):null,
        tab==="overview"&&(!panel||panel.capabilities?.llbot)?h(Card,{title:"Lucky Lillia Bot",kind:"control",
          hint:panel?.systemd?"QQ 独立协议服务。管理页通过 SSH 转发访问。":"QQ 独立协议服务。首次登录请在管理页扫码。"},
          h("p",{className:"fb-service-status",role:"status"},qqReady?"QQ 已连接，账号核验通过。":
            llbotReady?"服务已启动，等待 QQ 连接。":llbotOffline?"服务已停止。":"暂时无法确认服务状态。"),
          h("div",{className:"fb-actions"},
            h("button",{type:"button",className:"fb-btn",disabled:operating||llbotReady||qqReady,onClick:()=>host("llbot-start")},"启动 LLBot"),
            h("button",{type:"button",className:"fb-btn",disabled:operating||llbotOffline,onClick:()=>host("llbot-stop")},"停止 LLBot"),
            !panel?.systemd&&h("button",{type:"button",className:"fb-btn",disabled:operating,onClick:()=>host("llbot")},"打开 LLBot 设置"))):null,
        tab==="plugins"?(panel&&!panel.capabilities?.plugins?h("p",{className:"fb-note"},"当前宿主或角色没有插件审核权限。"):h(PluginReviews,{latest:pluginReview,operating})):null,
        tab==="maintenance"?h(Maintenance,{info:maintenance,host,locked:operating,alias:instanceName(panel?.alias),refresh}):null,
        tab==="work"?h(TaskQueue,{work:state?.work,busy,submit}):null,
        tab==="work"?(state?.work?h(WorkPanel,{work:state.work,busy,submit}):h("p",{className:"fb-note"},"未连接工作设备。请检查核心与 Windows 工作端。")):null,
        tab==="access"?h(ConnectGuide,{platforms,host,operating,status:health,desktop:!panel||panel.capabilities?.desktop}):null,
        tab==="access"?h(PlatformAccess,{state,usageMode,busy,submit}):null,
        tab==="chat"?h("div",{className:"fb-stack"},



        h(Card,{title:"聊天时查阅网页",hint:"设置普通聊天能否按需查阅网页。",
          action:toggle("聊天时查阅网页",state?.features?.webresearch===true,busy||!state,flag=>submit("chat",flag?"web-on":"web-off"))}),
        h("div",{style:{display:"grid",gridTemplateColumns:"repeat(auto-fit,minmax(min(100%,290px),1fr))",gap:"12px"}},
          h(CommandsCard,{state,usageMode,busy,submit}),
          h(Card,{title:"开发者模式",hint:"关闭后使用日常模式，精简帮助并始终开启自然语言指令。",
            action:toggle("开发者模式",usageMode==="developer",busy||operating||!usageMode,
              flag=>host(flag?"mode-developer":"mode-daily"))})),
        state?.personal?h(Card,{title:"主人私聊偏好",hint:"只影响已绑定的主人，不改变群聊或其他人的偏好。"},
          h("div",{className:"fb-pref"},
            label("个人回复长度",pick(["简短","标准","详细"],state.personal,
              next=>submit("chat","personal",[next]),{disabled:busy})),
            ...[
              ["主人私聊自然语言指令","owner-commands",usageMode==="daily"||state.commands?.owner,usageMode!=="developer"||!state.commands?.global],
              ["允许私聊联网","owner-web",state.ownerWeb,!state.features?.webresearch],
              ["展示检索来源","owner-sources",state.ownerSources,false],
            ].map(([name,action,enabled,locked])=>h("div",{key:action,className:"fb-row"},
              name,toggle(name,!!enabled,busy||locked||enabled===undefined,flag=>submit("chat",action+(flag?"-on":"-off"))))))):null,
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
          action:toggle("自主更新兴趣",values?.bot?.learning===true,busy||!state,flag=>submit("bot",flag?"learn-on":"learn-off"))})):null);
    }

    const healthLabels = {
      ready:"正常", starting:"启动中", unavailable:"不可用", degraded:"部分可用", offline:"未连接", unknown:"待确认", disabled:"已停用",
    };

    function HealthPanel({health, title="健康检查", connectionError, loading, reloadRequired, refreshing, refresh}) {
      const last=health?.lastSuccess;
      const lastKnown=last&&last<health.checked_at?new Date(last).toLocaleString("zh-CN"):null;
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
              : lastKnown?"最近一次成功检查 "+lastKnown+"，本次探测未完成。":"检查时间 "+checked) : null));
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

    const panelStyle = `
.fb-page{--fb-text:#101e43;--fb-muted:#53617d;--fb-line:#dce3f2;--fb-accent:#3659bb;--fb-paper:#fff;--fb-soft:#f5f7fd;--fb-pick:#e5ecff;--fb-on-accent:white;color-scheme:light;container-type:inline-size;background:var(--fb-paper);max-width:none;padding:0;line-height:1.55;font-family:Inter,"Segoe UI","Microsoft YaHei",sans-serif;overflow-wrap:anywhere;accent-color:var(--fb-accent)}
.fb-page[data-theme=dark]{--fb-text:#ecf1ff;--fb-muted:#aebbd9;--fb-line:#303e61;--fb-paper:#151f38;--fb-soft:#10182c;--fb-pick:#233866;--fb-accent:#a9c2ff;--fb-on-accent:#0b1949;color-scheme:dark}
.fb-page *{box-sizing:border-box}
.fb-frame{display:grid;grid-template-columns:224px minmax(0,1fr);min-height:var(--fb-height,640px)}
.fb-rail{background:var(--fb-soft);border-right:1px solid var(--fb-line);padding:26px 16px;display:flex;flex-direction:column;gap:24px}
.fb-brand,.fb-link,.fb-foot,.fb-context{display:flex;align-items:center;gap:11px}
.fb-brand{font-weight:650;font-size:17px;padding:0 10px;letter-spacing:.04em}
.fb-brand img{width:38px;height:38px;flex:none}
.fb-group{display:grid;gap:3px;margin-bottom:21px}
.fb-group small{font-size:12px;color:var(--fb-muted);margin:0 12px 5px}
.fb-link{border:0;border-radius:7px;background:none;color:var(--fb-text);text-align:left;cursor:pointer;padding:8px 12px;white-space:nowrap}
.fb-link svg{width:18px;height:18px;color:var(--fb-muted)}
.fb-link:hover{background:color-mix(in srgb,var(--fb-muted) 9%,transparent)}
.fb-link[aria-current]{background:var(--fb-pick);color:var(--fb-accent);font-weight:600}
.fb-link[aria-current] svg{color:inherit}
.fb-foot{margin-top:auto;justify-content:space-between;padding:0 4px}
.fb-content{width:100%;max-width:996px;margin:0 auto;padding:32px clamp(24px,5cqi,70px) 60px;min-width:0}
.fb-context{color:var(--fb-muted);font-size:12px;flex-wrap:wrap;gap:8px;margin-bottom:22px;font-variant-numeric:tabular-nums}
.fb-context strong{color:var(--fb-text);font-weight:550}
.fb-signal{margin-left:auto;display:flex;align-items:center;gap:7px}
.fb-signal:before,.fb-health-badge:before{content:"";width:6px;height:6px;background:currentColor;border-radius:50%;display:inline-block}
.fb-signal[data-live=true]:before{background:var(--fb-accent)}
.fb-head h2{font-size:24px;font-weight:650;letter-spacing:.015em;margin:0 0 7px}
.fb-content .fb-note{margin-bottom:16px;font-size:13px;border-radius:0 6px 6px 0}
.fb-content .fb-card{background:var(--fb-paper);padding:20px 22px;border-radius:10px}
.fb-content .fb-stack{gap:14px;grid-template-columns:minmax(0,1fr)}
.fb-content .fb-row>div{min-width:0}
.fb-content .fb-card>.fb-row:first-child>div:first-child:has(+.fb-switch){flex:1}
.fb-content .fb-switch{flex:none}
.fb-content .fb-card>.fb-row:first-child:has(>.fb-switch){align-items:flex-start}
.fb-content .fb-card>.fb-row:first-child>.fb-switch{margin-top:1px}
.fb-content .fb-health-list{display:block;margin-top:14px}
.fb-content .fb-health-entry{display:grid;grid-template-columns:minmax(0,1fr) 100px;align-items:center;gap:3px 14px;padding:14px 0;border:0;border-top:1px solid var(--fb-line);border-radius:0;background:none}
.fb-content .fb-health-entry:last-child{padding-bottom:0}
.fb-content .fb-health-heading{display:contents}
.fb-content .fb-health-entry .fb-muted{grid-column:1;margin:0}
.fb-content .fb-health-badge{grid-area:1/2/3/3;display:flex;gap:7px;align-items:center;justify-self:end;color:var(--fb-muted);background:none;border:0;padding:0;font-size:13px}
.fb-content .fb-health-badge[data-state=ready]{color:var(--fb-accent)}
.fb-content .fb-health-badge:is([data-state=offline],[data-state=degraded],[data-state=unavailable]){color:light-dark(#9f5618,#f0b879)}
.fb-content fieldset{min-inline-size:0}
.fb-page .fb-body{margin:0;padding:0;border:0;min-inline-size:0}
.fb-page .fb-knob{background:white}
.fb-page .fb-switch[aria-checked=true]{background:#4068d3}
.fb-page input,.fb-page select,.fb-page textarea{background:var(--fb-paper);font-size:14px;min-width:0}
.fb-page .fb-btn{font-size:13px;min-height:34px}
.fb-page .fb-btn:enabled,.fb-page summary{cursor:pointer}
.fb-page .fb-fields>*{max-width:100%}
.fb-record{border-top:1px solid var(--fb-line);margin-top:10px;padding-top:10px;color:var(--fb-muted);font-size:13px;font-variant-numeric:tabular-nums}
.fb-record strong{font-weight:550;color:var(--fb-text)}
.fb-page .fb-policy-entry{flex-wrap:wrap;gap:12px}
.fb-page .fb-content .fb-record{margin-top:12px}
.fb-page .fb-card>.fb-row+.fb-row,.fb-page .fb-card>.fb-row+.fb-row~.fb-row{margin-top:10px}
.fb-page input::placeholder,.fb-page textarea::placeholder{opacity:1;color:var(--fb-muted)}
.fb-page .fb-pref label:has(input[type=number]){flex-wrap:wrap}
.fb-policy-entry>div:first-child{flex:1 1 150px}
.fb-task-state{display:flex;align-items:center;gap:10px;font-size:13px}
.fb-content .fb-answer{margin-top:16px;display:grid;gap:10px}
.fb-content .fb-answer>.fb-btn{justify-self:start}
.fb-content .fb-answer .fb-record p{color:var(--fb-text);margin-top:6px;white-space:pre-wrap}
.fb-page :is(input,textarea){caret-color:var(--fb-accent)}
.fb-history{margin-top:16px}.fb-content ol.fb-list li+li{margin-top:8px}
.fb-mobile{display:none}
.fb-content .fb-health{margin-block:0 18px}
.fb-pref>*{padding:13px 0;border-bottom:1px solid var(--fb-line)}
.fb-pref>*:last-child{padding-bottom:0;border:0}
.fb-pref .fb-field{display:flex;justify-content:space-between;align-items:center;font-size:14px;color:var(--fb-text)}
.fb-content .fb-health-entry{padding-block:12px}
.fb-page .fb-card+.fb-card{margin-block-start:0}
.fb-content .fb-head{margin-bottom:20px}
.fb-page .fb-health-badge{background:transparent!important}
.fb-page .fb-card-head{align-items:center;gap:12px}
.fb-page .fb-card-head>div:first-child{flex:1 1 180px}
.fb-page .fb-card-head:not(:last-child){margin-block-end:16px}
.fb-page [data-kind=control]>.fb-card-head:not(:last-child){margin:0}
.fb-page .fb-health-entry .fb-muted{padding-top:3px}
.fb-page .fb-card-head h3{margin:0;line-height:1.45;font-size:16px}
.fb-page .fb-card-head p,.fb-page .fb-explain{margin-block-start:7px;line-height:1.7}
.fb-page .fb-field{gap:7px;font-size:13px}
.fb-page .fb-field>span{white-space:normal}
.fb-page .fb-card>.fb-field+.fb-field,.fb-page .fb-card>p+p,.fb-page .fb-review-block>.fb-field{margin-block-start:12px}
.fb-page .fb-card>.fb-field:not(.fb-wide){max-width:400px}
.fb-page .fb-btn,.fb-page :is(select,input:not([type=checkbox]),textarea){min-height:36px;padding:7px 11px}
.fb-page .fb-btn{font-weight:500;line-height:1.5;text-decoration:none}
.fb-page .fb-btn:disabled{cursor:not-allowed}
.fb-page input[type=checkbox]{width:16px;height:16px;min-height:0;margin:0;accent-color:var(--fb-accent)}
.fb-content .fb-note{border:0;border-radius:8px;padding:12px 14px;background:var(--fb-soft);color:var(--fb-muted)}
.fb-content .fb-note[role=alert]{background:light-dark(#fff2ee,#402635);color:light-dark(#9c342b,#ffbdaf)}
.fb-overview{display:grid;gap:16px;margin-top:16px}
.fb-overview .fb-health{margin:0}
.fb-page [data-kind=control]{display:grid;grid-template-columns:1fr auto;align-items:center;gap:12px 18px;background:var(--fb-soft)}
.fb-page [data-kind=control] :is(.fb-card-head,.fb-platform-picker,.fb-service-status,.fb-actions,.fb-extra){margin:0}
.fb-page [data-kind=control] .fb-extra .fb-actions{margin-top:10px}
.fb-page [data-kind=control] .fb-service-status{color:var(--fb-muted);font-size:13px}
.fb-page [data-kind=control]>:is(p,.fb-extra){grid-column:1/-1}
.fb-console{grid-area:1/2;display:flex;flex-wrap:wrap;gap:8px}
.fb-page .fb-console .fb-btn{background:var(--fb-paper)}
.fb-page .fb-console .fb-btn:hover{color:var(--fb-accent)}
.fb-page [data-kind=control]>.fb-actions{align-self:end;justify-self:end}
.fb-page .fb-platform-picker{gap:8px}
.fb-page .fb-platform-picker label{border:1px solid var(--fb-line);background:var(--fb-paper);padding:7px 10px;border-radius:8px;font-size:13px}
.fb-page .fb-platform-picker label:has(:checked){background:var(--fb-pick);border-color:var(--fb-accent)}
.fb-page .fb-platform-picker label:has(:disabled){color:var(--fb-muted)}
.fb-page [data-kind=resources]{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,148px),1fr));gap:16px}
.fb-page [data-kind=resources] :is(.fb-card-head,.fb-note){grid-column:1/-1;margin:0}
.fb-page [data-kind=resources] .fb-record{display:grid;gap:5px;border:none;margin:0;padding:0}
.fb-page [data-kind=resources] strong{font-size:15px}
.fb-page .fb-health-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,285px),1fr));column-gap:28px}
.fb-page .fb-health-entry{grid-template-columns:minmax(0,1fr) auto;align-content:start}
.fb-page .fb-health-entry .fb-muted{grid-column:1/-1;line-height:1.65}
.fb-page .fb-health-entry .fb-health-badge{grid-area:1/2}
.fb-page [data-kind=about] h3{font-size:24px}
.fb-page [data-kind=about] .fb-card-head{flex-direction:row-reverse;justify-content:start}
.fb-page [data-kind=about] a{display:inline-flex;align-items:center;color:var(--fb-accent)}
.fb-catalog-bar,.fb-filters{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.fb-catalog-bar{justify-content:space-between;gap:14px}
.fb-page .fb-catalog-bar input{flex:1 1 160px;max-width:260px}
.fb-filters button{cursor:pointer;border:0;color:var(--fb-muted);background:none;border-radius:7px;padding:7px 9px;font-size:13px}
.fb-filters button:hover{background:var(--fb-soft)}
.fb-filters button[aria-pressed=true]{background:var(--fb-pick);color:var(--fb-accent);font-weight:600}
.fb-filters span{margin-left:7px;font-variant-numeric:tabular-nums}
.fb-empty{background:var(--fb-soft);padding:38px 18px;text-align:center;border-radius:10px;margin-top:20px}
.fb-empty p{margin-top:8px}
.fb-gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,210px),1fr));gap:14px;margin-top:18px;align-items:start}
.fb-tile{border:1px solid var(--fb-line);border-radius:10px;padding:16px}
.fb-tile:hover{border-color:var(--fb-accent)}
.fb-tile[open]{grid-column:1/-1}
.fb-tile>summary{display:grid;align-items:center;grid-template-columns:42px minmax(0,1fr) 18px;gap:12px;list-style:none}
.fb-tile[open]>summary{border-bottom:1px solid var(--fb-line);padding-bottom:14px;margin-bottom:16px}
.fb-tile[open] .fb-chevron{transform:rotate(180deg)}
.fb-monogram{display:grid;place-items:center;color:var(--fb-accent);background:var(--fb-pick);height:42px;border-radius:11px;font-size:21px;font-weight:650}
.fb-tile-name{display:grid;gap:4px;font-weight:600}
.fb-tile-name small{font-weight:400;color:var(--fb-muted)}
.fb-tile-status{grid-column:1/-1;justify-self:start;background:var(--fb-soft);color:var(--fb-accent);border-radius:5px;padding:4px 8px;font-size:12px}
.fb-tile[data-status=pending] .fb-tile-status{background:light-dark(#fff1dc,#423528);color:light-dark(#885112,#ffd28a)}
@container(max-width:960px){
 .fb-page [data-kind=control]{grid-template-columns:minmax(0,1fr)}
 .fb-page [data-kind=control]>.fb-actions{justify-self:start}
 .fb-console{grid-area:auto;border-top:1px solid var(--fb-line);padding-top:12px}
}
@container(max-width:800px){
 .fb-frame{display:block}.fb-rail{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;padding:14px 16px 0;border:0;border-bottom:1px solid var(--fb-line)}
 .fb-brand{padding:0;font-size:16px}.fb-brand img{width:30px;height:30px}.fb-foot{grid-area:1/2;margin:0;padding:0}
 .fb-rail nav{display:none}
 .fb-page[data-embedded=true] .fb-rail{grid-template-columns:auto minmax(0,1fr) auto;align-items:center;padding:12px 14px;gap:10px}
 .fb-page[data-embedded=true] .fb-brand span{display:none}
 .fb-page[data-embedded=true] .fb-foot{grid-area:1/3}
 .fb-page[data-embedded=true] .fb-mobile{grid-column:2;margin:0;min-height:36px}
 .fb-page .fb-mobile{display:block;grid-column:1/-1;width:100%;min-height:40px;margin-bottom:14px}
 .fb-group{display:contents}.fb-group small{display:none}.fb-link{padding:8px;gap:6px}
 .fb-content{padding:18px 16px 40px}.fb-head h2{font-size:21px}.fb-content .fb-card{padding:16px}
 .fb-context{margin-bottom:14px}.fb-content .fb-health-entry{grid-template-columns:minmax(0,1fr) 76px}
}
@container(max-width:500px){
 .fb-page .fb-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,142px),1fr))}
 .fb-page .fb-field>span{white-space:normal}.fb-page .fb-btn{min-height:38px}
 .fb-page .fb-content{padding:16px 12px 36px}.fb-rail{padding-inline:12px}.fb-brand{gap:6px;font-size:15px}.fb-foot{gap:6px}.fb-context .fb-signal{margin-left:0}
}
@container(max-width:420px){
 .fb-admit{display:grid;grid-template-columns:1fr 1fr}.fb-admit input{grid-column:1/-1;width:100%}
 .fb-pref form.fb-row .fb-btn,.fb-pref form.fb-row label{width:100%}
 .fb-task-state{width:100%;justify-content:space-between}
}
@media(prefers-reduced-motion:reduce){.fb-page *{transition:none!important}}
`;
    const groups=[
      ["实例",[
        ["overview","运行总览","管理核心、启动平台及连接状态。","M3 12h4l3-8 4 16 3-8h4"],
        ["plugins","插件中心","审核插件、管理工具范围与反馈问题。","M4 4h6a2 2 0 1 1 4 0h6v6a2 2 0 1 0 0 4v6H4V4Z"],
        ["work","任务与设备","检查工作端连接与桌面效果。","M3 4h18v13H3zM8 21h8m-4-4v4"],
      ]],
      ["对话",[
        ["chat","聊天与指令","管理联网、自然语言指令与回复习惯。","M4 4h16v13H9l-5 4zM8 9h8m-8 4h5"],
        ["access","平台准入","管理 QQ 与飞书的群和账号访问权限。","M12 2 3 6v5q1 7 9 11 8-4 9-11V6zM8 12l3 3 5-6"],
        ["memory","长期记忆","检查长期记忆服务，按会话管理记忆。","M5 5a7 3 0 1 0 14 0 7 3 0 1 0-14 0v14a7 3 0 0 0 14 0V5M5 12a7 3 0 0 0 14 0"],
      ]],
      ["Bilibili",[
        ["account","账号与连接","核对账号授权和平台依赖。","M8 9a4 4 0 1 0 8 0 4 4 0 1 0-8 0M4 21a8 6 0 0 1 16 0"],
        ["interests","兴趣偏好","选择希望收到的推荐主题。","M12 21 4 13C-2 6 7 1 12 7 17 1 26 6 20 13Z"],
        ["schedules","活动日程","设置探索、每日推荐与日总结的时段和授权。","M4 5h16v16H4zM8 3v5m8-5v5M4 11h16m-12 5h3"],
        ["interaction","互动策略","管理公开互动范围与回复限制。","M3 8h17l-5-5M21 16H4l5 5"],
      ]],
      ["管理",[
        ["maintenance","运维与恢复","管理模型、分段回复、版本与本机恢复点。","M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5"],
        ["about","关于","项目与版本信息。","M12 2a10 10 0 1 0 .01 0M12 11v6m0-10v.2"],
      ]],
    ];
    const auditSections={task:"工作任务",group:"群聊偏好",memory:"主人记忆",host:"服务与插件",chat:"聊天与设备",bot:"自主兴趣",mine:"推荐兴趣",interaction:"互动策略",
      "platform-access":"平台准入",schedule:"自主探索","daily-recommendation":"每日推荐",policy:"日总结","reply-policy":"自动回复"};
    const auditActions={"backup-create":"创建备份","backup-verify":"验证恢复","segments-on":"启用分段","segments-off":"停用分段",
      "model-select":"模型切换","release-upgrade":"切换版本","release-rollback":"回滚版本",cancel:"请求取消",
      status:"状态",search:"检索",cards:"内容卡",update:"更正",cooldown:"插话冷却",mode:"群聊模式","start-selected":"启动所选平台","restart-selected":"重启所选平台",start:"启动核心",stop:"关闭核心",
      restart:"重启核心","web-on":"开启联网","web-off":"关闭联网",personal:"回复长度",persona:"聊天偏好",
      "persona-reset":"恢复聊天偏好","mode-daily":"切换日常模式","mode-developer":"切换开发者模式",
      add:"添加",remove:"移除",on:"开启",off:"关闭",save:"保存",full:"完全模式",restricted:"受限模式"};
    function actionName(action) {
      const [section,key]=action.split(".");
      return (auditSections[section]||section)+" · "+(auditActions[key]||key);
    }
    const auditLabels={pending:"结果待核对",accepted:"已受理",completed:"已完成",queued:"等待回执",applied:"已保存",rejected:"未通过"};
    const instanceName=alias=>display(alias).replace(/^N\d{2,}$/i,"独立测试实例")||"本机实例";
    function Connection({live,error,loaded}) {
      const [seconds,setSeconds]=useState(0);
      useEffect(()=>{
        setSeconds(0);
        if (!live) return;
        const start=Date.now();
        const timer=setInterval(()=>setSeconds(Math.floor((Date.now()-start)/1000)),1000);
        return ()=>clearInterval(timer);
      },[live]);
      const duration=[Math.floor(seconds/3600),Math.floor(seconds/60)%60,seconds%60]
        .map(v=>String(v).padStart(2,"0")).join(":");
      return h("span",{className:"fb-signal","data-live":live,title:"本次页面与核心设置服务的连续连接时长"},
        error?"连接中断":live?"已连接 "+duration:loaded?"设置离线":"连接中");
    }
    function About({panel}) {
      const repo="https://github.com/WhiteApricot/Fat-Fish-Assistant";
      return h("div",{className:"fb-stack"},
        h(Card,{title:"肥鱼助手",kind:"about",action:h("img",{src:"/ffa-bilibili/FatFish.svg",alt:"",width:78,height:78})},
          h("p",null,"基于 AstrBot 的个人助手，连接 QQ、飞书和 Bilibili。在同一个工作区管理对话、记忆、插件和跨设备任务。"),
          h("div",{className:"fb-actions"},...[["项目主页",""],["使用指南","/blob/main/docs/QUICK_START.md"],["反馈问题","/issues"]].map(([title,url])=>
            h("a",{key:url,className:"fb-btn",href:repo+url,target:"_blank",rel:"noopener noreferrer"},title)))),
        h(Card,{title:"项目信息"},...[["维护者","WhiteApricot"],["开源许可","GNU AGPL v3"],
          ["管理入口",panel?panel.host+" · 独立面板":"DeepSeek Harness"],...(panel?.version?[["面板源码版本","v"+panel.version]]:[])]
          .map(([name,value])=>h("div",{className:"fb-row fb-record",key:name},name,h("strong",null,value)))));
    }
    function Shell({tab,setTab,data,error,children}) {
      const [theme,setTheme]=useState(()=>{try{return localStorage.getItem("fish.theme")||"auto";}catch{return "auto";}});
      const [dark,setDark]=useState(()=>window.matchMedia?.("(prefers-color-scheme:dark)").matches);
      useEffect(()=>{
        const media=window.matchMedia("(prefers-color-scheme:dark)");
        const update=()=>setDark(media.matches);
        media.addEventListener("change",update);
        return ()=>media.removeEventListener("change",update);
      },[]);
      const panel=data?.panel;
      const [,title,description]=groups.flatMap(g=>g[1]).find(item=>item[0]===tab);
      const live=!!data?.state?.status&&!error;
      const icon=path=>h("svg",{"aria-hidden":true,viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",strokeWidth:1.7,strokeLinecap:"round",strokeLinejoin:"round"},h("path",{d:path}));
      return h("div",{className:"fb-page","data-embedded":!window.fishPanel,"data-theme":theme==="auto"?(dark?"dark":"light"):theme,style:window.fishPanel?{"--fb-height":"100vh"}:{}},
        h("style",null,styles+panelStyle),
        h("div",{className:"fb-frame"},
          h("aside",{className:"fb-rail"},
            h("div",{className:"fb-brand"},h("img",{src:"/ffa-bilibili/FatFish.svg",alt:""}),h("span",null,"肥鱼助手")),
            h("select",{className:"fb-mobile","aria-label":"切换设置分类",value:tab,onChange:e=>setTab(e.target.value)},
              ...groups.map(([name,items])=>h("optgroup",{key:name,label:name},
                ...items.map(([key,text])=>h("option",{key,value:key},text))))),
            h("nav",{"aria-label":"设置分类"},...groups.map(([name,items])=>
              h("div",{key:name,className:"fb-group"},h("small",null,name),...items.map(([key,text,,path])=>
                h("button",{type:"button",className:"fb-link",key,"aria-current":tab===key?"page":undefined,
                  onClick:()=>setTab(key)},icon(path),text))))),
            h("div",{className:"fb-foot"},pick([["auto","跟随系统"],["light","浅色"],["dark","深色"]],theme,v=>{
              setTheme(v);try{localStorage.setItem("fish.theme",v);}catch{}
            },{"aria-label":"外观主题"}),window.fishPanel?h("button",{type:"button",className:"fb-btn",onClick:window.fishPanel.logout},"退出"):null)),
          h("div",{className:"fb-content"},
            h("div",{className:"fb-context"},h("strong",null,panel?instanceName(panel.alias):"DeepSeek Harness"),
              panel?panel.host+" · "+(panel.role==="admin"?"管理员":"只读"):null,
              h(Connection,{live,error,loaded:!!data})),
            h("header",{className:"fb-head"},h("h2",null,title),h("p",{className:"fb-muted"},description)),
            h("fieldset",{className:"fb-body",onInputCapture:e=>{
              const card=e.target.closest(".fb-card");
              if (!window.fishPanel && card && revision && !drafts.has(card)) drafts.set(card,revision);
            },disabled:panel?.role==="viewer"&&!["overview","memory","about"].includes(tab)},children),
            tab==="overview"&&panel?.history?.length?h("div",{className:"fb-history"},h(Card,{title:"最近操作"},...panel.history.map(item=>
              h("div",{key:item.id,className:"fb-row fb-record"},h("span",null,new Date(item.at).toLocaleString("zh-CN")," · ",actionName(item.action)),h("strong",null,auditLabels[item.result]))))):null)));
    }

    function Settings() {
      const [tab,setTab] = useState("overview");
      const chat=!["account","interests","schedules","interaction"].includes(tab);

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
            setData(previous=>({...current,result:current.result?.section==="memory"?null:current.result,usageMode:current.usageMode ?? previous?.usageMode}));
            setConnectionError(settingsConnectionError(current));
            return current;
          }).finally(()=>{request.current=null;});
        }
        return request.current;
      };
      async function readBiliDeps() {
        if (chat || window.fishPanel) return;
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

        return ()=>{mounted=false;clearTimeout(timer);};
      },[]);
      useEffect(()=>{if (!chat) void readBiliDeps();},[chat]);
      async function submit(section, action, values=[],onPrivateResult) {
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
              if (section==="memory") {
                onPrivateResult?.(current.result.message||"当前没有可显示的结果。");
                return current.result.ok===true;
              }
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
      const llbotStatus=data?.health?.components?.find(item=>item.name==="LLBot 控制台")?.status;
      const llbotOffline=llbotStatus==="offline";
      const qqExpected=data?.platforms?.enabled?.includes("qq");
      const readiness=(chat&&llbotOffline&&qqExpected ? "LLBot 不在运行中，QQ 暂未连接。"
        : display(data?.state?.status?.owner)) || (!data?"正在连接设置服务…":!values&&tab!=="overview"?"设置快照不可用，请检查核心和主人身份。":"");
      const busy=!!pending || !!connectionError || !!data?.settings_pending || !values;
      const recommendationOutcome=display(data?.state?.status?.["daily-recommendation"] || data?.state?.status?.recommend).split("\n")
        .find(line=>line.startsWith("最近一次："));
      const queued=data?.settings_pending && !pending ? "肥鱼助手正在处理一条设置，页面会自动刷新。" : "";
      const connectionNote=tab==="maintenance"&&!data?.state?null:connectionError;
      const notice=error || receipt || connectionNote || slowSave || queued || (tab!=="maintenance"&&readiness)
        ? h("p",{className:"fb-note",role:error||connectionError?"alert":"status"},
            display(error)||(receipt||display(connectionNote))||(slowSave?"正在保存，请稍候。":receipt||queued||readiness)) : null;
      const biliRows=window.fishPanel?[]:(biliDeps && Array.isArray(biliDeps.items))
        ? biliDeps.items.filter(item=>typeof item?.name==="string"&&typeof item.ok==="boolean")
            .map(item=>({name:item.name,status:item.ok?"ready":"offline"}))
        : [{name:"BiliWhale 依赖检查",status:"unknown",detail:biliDeps===false?"依赖检查暂不可用。":"正在读取依赖状态。"}];
      const health=chat ? (data?.health ?? data?.state?.health) :
        {...data?.bili_health,components:[...biliRows,...(data?.bili_health?.components||[])]};
      const healthPanel=h(HealthPanel,{health,title:chat?"健康检查":"Bilibili 健康检查",connectionError,loading:!data&&!connectionError,
        reloadRequired:!!data && !data.health && !data.state?.health && !connectionError, refreshing,refresh:refreshHealth});
      const wrap=(...nodes)=>h(Shell,{tab,data,error:connectionError,setTab:key=>{setTab(key);setReceipt("");setError("");}},...nodes);
      if (tab==="about") return wrap(h(About,{panel:data?.panel}));
      if (tab==="overview" && data?.panel?.role==="viewer") return wrap(notice,healthPanel);
      if (data?.panel?.role==="viewer" && tab!=="chat") return wrap(h("p",{className:"fb-note"},"只读账户可查看运行总览和全局功能状态。"));
      if (data?.panel?.role==="viewer") return wrap(h(Card,{title:"全局功能状态"},
        ...[["webresearch","联网查阅"],["naturalcommand","自然语言指令"]].map(([key,title])=>
          h("div",{className:"fb-row fb-record",key},title,!values?.chat?"状态未知":values.chat.features[key]?"已开启":"已关闭"))));
      if (tab==="memory") return wrap(notice,h("div",{className:"fb-stack"},
        h(HealthPanel,{title:"记忆服务",health:{...health,components:health?.components?.filter(row=>row.name==="长期记忆")},refreshing,refresh:refreshHealth}),
        h(MemoryTools,{busy,submit}),
        h(Card,{title:"会话内管理",hint:"为保护私人内容，请在本人私聊或有管理权限的群内发送指令。"},
          h("p",null,"查看状态 · /memory status"),h("p",null,"检索本人记忆 · /memory search 关键词"),
          h("p",null,"启用或暂停 · /memory on 或 /memory off"),h("p",null,"群记忆 · /groupmemory status"))));
      if (chat) return wrap(

        notice,h(ChatPanel,{tab,health,maintenance:data?.maintenance,refresh:refreshHealth,hostPending:pending?.section==="host",panel:data?.panel,values,busy,submit,pluginReview:data?.pluginReview,usageMode:pending?.usageMode ?? data?.usageMode,lifecycle:data?.lifecycle,ownerReady:!!data?.state?.status&&!data.state.status.owner,qqReady:data?.health?.components?.some(item=>item.name==="QQ"&&item.status==="ready"),
          platforms:data?.platforms,llbotOffline,qqExpected,llbotReady:llbotStatus==="ready",host:async (action,values=[])=>{
          const mode=action==="mode-developer"?"developer":action==="mode-daily"?"daily":null;
          if (sent.current) return false;
          sent.current=true;
          setPending({section:"host",action,values,usageMode:mode});
          setError("");setReceipt("");
          try {
            if (action==="start" && data?.panel?.systemd && data?.state &&
                JSON.stringify([...values].sort())!==JSON.stringify([...(data.platforms?.enabled||[])].sort())) {
              setError("请点击「重启所选」以应用新的平台选择。"); return false;
            }
            if (action==="llbot-stop" && !window.confirm("停止「"+instanceName(data?.panel?.alias)+"」的 LLBot 将中断 QQ 收发，其他平台不受影响。确定停止？")) return false;
            if (["stop","restart"].includes(action) && !window.confirm((action==="stop"?"关闭":"重启")+"「"+instanceName(data?.panel?.alias)+"」将中断聊天连接。可从运行总览重新启动，确定继续？")) return false;
            const requestAction=(!data?.panel?.systemd||data.panel.capabilities?.platforms)&&["start","restart"].includes(action)?action+"-selected":action;
            const result=await api(endpoint,{section:"host",action:requestAction,values});
            if (mode) {
              if (request.current) await request.current.catch(()=>null);
              setData(previous=>({...previous,usageMode:mode}));
            }
            setReceipt(display(result.message));
            if (["llbot","llbot-start","llbot-stop"].includes(action)) await refreshHealth();
            return true;
          }
          catch(err) { setError(err.message); return false; }
          finally {
            sent.current=false;setPending(null);
          }
        }}),tab==="overview"?h("div",{className:"fb-overview"},
          h(Inventory,{info:data?.maintenance,review:data?.pluginReview}),healthPanel):null);

      const interactionMode=values?.interaction?.mode || (values?.interaction?.enabled?"restricted":"off");
      return wrap(notice,
        tab==="account"?h("div",{className:"fb-stack"},
          window.fishPanel?h(Card,{title:"平台授权",hint:"请通过受信任的 Bilibili 授权入口完成扫码。面板不接收 Cookie。"},
            ...Object.entries(data?.state?.features||{}).map(([key,value])=>h("div",{key,className:"fb-row"},key,value===true?"已开启":"未开启"))):h(BotLogin),healthPanel):null,







        h("div",{className:"fb-stack",hidden:tab!=="interests"},
          h(Interest,{section:"mine",title:"推荐给我的内容",hint:"这些主题用来给你挑选推荐。开启每日推荐后，可公开的主题也会用于在 B 站找视频。",
            state:values?.mine,busy,submit}),
          h("p",{className:"fb-muted"},"肥鱼助手自己的兴趣可以在「聊天与指令」设置。")),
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
          h(Card,{title:"互动模式",hint:"选择允许肥鱼助手公开评论和回复的内容范围。"},
            label("互动范围",pick([["off","禁用模式"],["restricted","受限模式"],["full","完全模式"]],
              interactionMode,
              value=>{
                if (value!=="full" || window.confirm("切换到完全模式后，肥鱼助手可能在公开内容下发表评论。可在互动策略中关闭，已发布的评论会保留。确定开启？"))
                  submit("interaction",value);
              },{disabled:busy})),
            h("p",{className:"fb-muted fb-explain"},interactionMode==="full"?"读完并生成内容卡后，可在公开视频或动态下发表评论并回复。":interactionMode==="restricted"?"仅在机器人自己和指定作者发布的内容下互动。":"停止公开互动，保留聊天、阅读和日程。")),
          interactionMode==="off"?null:h(ReplyPolicy,{state:values?.["reply-policy"],
            restricted:interactionMode==="restricted",busy,submit})));
    }

    return {
      inject: ["slots"],
      apply(ctx) {
        ctx.effect(() => ctx.slots.inject("settings.section", () => ctx.slots.register(
          {name:"settings.section",id:"ffa-bilibili-settings",order:7,label:() => "肥鱼助手"}, Settings),
        "肥鱼助手设置"), "肥鱼助手设置");




      },
    };
  },
});
