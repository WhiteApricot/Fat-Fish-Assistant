import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInNewContext} from "node:vm";
import {healthView, lifecycleResult} from "../examples/dsh/ffa-bilibili-settings/server.mjs";

const source = readFileSync(new URL("../examples/dsh/ffa-bilibili-settings/client.js", import.meta.url), "utf8");
const h = (tag, props, ...children) => ({tag, props, children});
const toggleStart = source.indexOf("function toggle(");
const panel = runInNewContext(
  source.slice(toggleStart, source.indexOf("\n    }", toggleStart) + 6)
  + source.slice(source.indexOf("function WorkPanel("), source.indexOf("function ChatPanel("))
  + ";WorkPanel", {h, Card: "card"}
);

test("Work controls follow device availability and disable actions during a request", () => {
  const calls = [];
  function controls(flags, busy = false) {
    const work = {...flags, effects: []};
    const view = panel({work, busy, submit: (...args) => calls.push(args)});
    return view.props.action.children;
  }
  const running = {canStop: true, canRestart: true};
  for (const [flags, enabled] of [[{canStart: true}, ["start"]], [running, ["stop", "restart"]], [{}, []]]) {
    const buttons = controls(flags);
    assert.deepEqual(buttons.filter(b => !b.props.disabled).map(b => b.props.key), enabled);
    for (const button of buttons) if (!button.props.disabled) button.props.onClick();
    assert.ok(controls(flags, true).every(b => b.props.disabled));
  }
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ["chat", "work-start", []], ["chat", "work-stop", []], ["chat", "work-restart", []]
  ]);
});

test("master switch and individual effect switches address different settings", () => {
  const calls = [];
  const work = {effects: [{name: "", enabled: false}, {name: "animation", enabled: false},
                          {name: "popup", enabled: true}]};
  const view = panel({work, submit: (...args) => calls.push(args)});
  for (const row of view.children.slice(0, work.effects.length)) row.children[1].props.onClick();
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ["chat", "effects-on", []], ["chat", "effects-on", ["animation"]], ["chat", "effects-off", ["popup"]]
  ]);
});

test("Work health ignores a status from a different process", () => {
  const health = pid => healthView({data: {pid: 1}}, {pid, work: "ready", work_detail: "connected"})
    .components.find(row => row.name === "Work APP");
  assert.equal(health(1).status, "ready");
  assert.equal(health(2).status, "unknown");
});

test("memory health gates core readiness while keeping legacy host support", () => {
  const rows = host => healthView({data:{pid:1, ...host}}, {pid:1}).components;
  const core = host => rows(host).find(row => row.name === "肥鱼助手核心");
  const memory = host => rows(host).find(row => row.name === "长期记忆");
  assert.equal(core({}).status, "ready");
  assert.equal(memory({}).status, "unknown");
  for (const memory_status of ["ready", "starting", "unavailable", "disabled", "unknown"]) {
    const host = {memory_status, core_ready: true};
    assert.equal(memory(host).status, memory_status);
    assert.ok(core(host).detail.includes(memory(host).detail));
    assert.equal(core(host).status, ["ready","disabled"].includes(memory_status) ? "ready" : "degraded");
    assert.equal(core({...host, core_ready:false}).status, "degraded");
  }
  assert.equal(memory({pid:null, memory_status:"ready"}).status, "unknown");
  assert.equal(memory({memory_status:"constructor"}).status, "unknown");
  assert.equal(core({dashboard:false, core_ready:true, memory_status:"ready"}).status, "degraded");
});

test("service results keep login hints and independently report memory readiness", () => {
  for (const action of ["start","restart"]) {
    const result = lifecycleResult(action, 0, "DESKTOP_RESULT:llbot_login\r\nDESKTOP_MEMORY:unavailable\r\n");
    assert.equal(result.detail, "llbot_login");
    assert.equal(result.state, "done");
    assert.match(result.memoryMessage, /长期记忆暂不可用/);
    assert.match(lifecycleResult(action, 0, "DESKTOP_MEMORY:starting").memoryMessage, /尚未就绪/);
    assert.equal(lifecycleResult(action, 0, "DESKTOP_RESULT:llbot_login").memoryMessage, undefined);
    assert.equal(lifecycleResult(action, 1, "DESKTOP_MEMORY:ready").state, "failed");
  }
  assert.equal(lifecycleResult("stop", 0, "DESKTOP_MEMORY:ready").memoryMessage, undefined);
});

const reviewSources = [new URL("../examples/dsh/ffa-bilibili-settings/", import.meta.url)];
if (process.env.FFA_TEST_DSH_PLUGIN_URL) reviewSources.push(new URL(process.env.FFA_TEST_DSH_PLUGIN_URL));

for (const [index, folder] of reviewSources.entries()) {
  const client = readFileSync(new URL("client.js", folder), "utf8");
  const server = readFileSync(new URL("server.mjs", folder), "utf8");
  const display = runInNewContext(client.slice(client.indexOf("const display ="),client.indexOf("const timeParts ="))+";display");
  test("settings expand product names in prose and preserve technical identifiers " + index, () => {
    assert.equal(display("FFA 正在等 DSH 启动"), "肥鱼助手 正在等 DeepSeek Harness 启动");
    const ids = "FFA_DSH_KEY X-FFA-Refresh-Health /DSH C:\\FFA\\bin DSH.json";
    assert.equal(display(ids), ids);
  });
  const digest = "8".repeat(64);
  const item = {plugin:"astrbot_plugin_demo",display_name:"好用的工具",author:"作者甲",sha256:digest,status:"pending",analysis:"需核对数据范围",
    issues:["命令冲突"], permissions:["全局管理员"], adaptations:["hello → demo_hello","查询 → demo_查询"],
    can_approve:true, can_analyze:true, can_revoke:false, requires_alias_verification:true};
  function handler(execFile) {
    return runInNewContext(server.slice(server.indexOf("const pluginActions ="),server.indexOf("async function hostAction("))
      + ";pluginAction", {
      execFile, hostProbe:null, hostCommand:async (_,action)=>({python:"python",argv:["controls",action]}),
      respond:(_,code,payload)=>({code,...payload}),
    });
  }

  test("plugin feedback stays off the command line and approvals bind to proposals " + index, async () => {
    const calls=[];
    const dispatch=handler((_,argv,options,done)=>{
      calls.push({argv:[...argv],options});
      const reply=()=>done(null,JSON.stringify({ok:true,message:"已排查"}));
      if (!argv.includes("plugin-feedback")) { reply(); return; }
      return {stdin:{on(){},end(text,encoding){
        calls.at(-1).problem=JSON.parse(text).problem;
        calls.at(-1).encoding=encoding;
        reply();
      }}};
    });
    const send=(action,values)=>dispatch("local",{action,values});
    for (const bad of [["",digest,"文字"],[item.plugin,"","文字"],["",""," "],["","","a".repeat(801)],
                       ["--plugin",digest,"注入"],["","","消息","额外参数"],["","",false]]) {
      assert.equal((await send("plugin-feedback",bad)).code,400);
    }
    assert.equal(calls.length,0);
    const problem="--plugin 只看到图片，没有回答";
    for(const values of [["","",problem],[item.plugin,digest,problem]]) {
      assert.equal((await send("plugin-feedback",values)).ok,true);
      const {argv,options,encoding,problem:received}=calls.at(-1);
      assert.ok(!argv.includes(problem));
      assert.equal(encoding,"utf8");
      assert.equal(received,problem);
      assert.equal(options.timeout,300000);
      assert.deepEqual(argv.slice(4),values[0]?["--plugin",item.plugin,"--sha256",digest]:[]);
    }
    const id="a".repeat(64);
    for (const op of ["plugin-feedback-source","plugin-feedback-apply","plugin-feedback-dismiss"]) {
      assert.equal((await send(op,[item.plugin,digest])).code,400);
      assert.equal((await send(op,["","",id])).code,400);
      assert.equal((await send(op,[item.plugin,digest,id])).ok,true);
      assert.deepEqual(calls.at(-1).argv.slice(-2),["--source-id",id]);
    }
    async function list(status) {
      const report={id,status,summary:"说明",impact:"影响",tests:[],files:["tools.py"],code:"hidden",problem};
      const render=handler((_,argv,options,done)=>done(null,JSON.stringify({reviews:[{...item,feedback:report}]})));
      return render("local",{action:"plugin-reviews",values:[]});
    }
    assert.equal((await list("invalid")).code,503);
    for (const status of ["active","source","proposal","native","conflict","existing","uncertain"]) {
      const {feedback}= (await list(status)).reviews[0];
      assert.equal(feedback.status,status);
      assert.equal(feedback.problem,undefined);
      assert.equal(feedback.code,undefined);
    }
  });

  test("DSH review controls pin CLI arguments and keep local data private " + index, async () => {
    const calls = [];
    let output = {reviews:[{...item, private_path:"hidden"}]};
    const dispatch = handler((python,argv,options,done)=>{
      calls.push({python,argv:[...argv],options});
      done(null,JSON.stringify(output));
    });
    const call = (action,values=[])=>dispatch("instance",{action,values});
    const data = await call("plugin-reviews");
    assert.equal(data.code,200);
    assert.equal(data.reviews[0].private_path,undefined);
    assert.equal(data.reviews[0].tools.length,0);
    assert.equal(data.reviews[0].owner_tools,false);
    assert.deepEqual(calls[0].argv,["-X","utf8","controls","plugin-reviews"]);
    for (const [action,values] of [
      ["plugin-reviews",["extra"]],["plugin-approve",["--instance",digest]],
      ["plugin-reject",[item.plugin,digest,"accept-risk"]],["plugin-reject",[item.plugin,"invalid"]],
      ["plugin-revoke",[item.plugin,digest,"alias-verified"]],["plugin-approve",[item.plugin,"wrong"]],
      ["plugin-analyze",["../folder",digest]],["plugin-install",[item.plugin,digest]],
      ["plugin-dialog-on",[item.plugin,digest,"extra"]],["plugin-dialog-off",[item.plugin]],
    ]) assert.equal((await call(action,values)).code,400);
    assert.equal(calls.length,1);
    output={ok:true,message:"已完成"};
    for (const action of ["plugin-analyze","plugin-approve","plugin-reject","plugin-revoke","plugin-dialog-on","plugin-dialog-off","plugin-tools-on","plugin-tools-global","plugin-tools-off"]) {
      const response=await call(action,[item.plugin,digest]);
      assert.equal(response.message,"已完成");
      assert.deepEqual(calls.at(-1).argv.slice(3),[action,"--plugin",item.plugin,"--sha256",digest]);
      assert.equal(calls.at(-1).options.windowsHide,true);
      if (action==="plugin-dialog-on") assert.ok(calls.at(-1).options.timeout>=200000);
      if (action==="plugin-analyze") assert.ok(calls.at(-1).options.timeout>90000);
    }
    const catalog="3".repeat(64);
    for (const action of ["plugin-adapt","plugin-draft-allow","plugin-draft-deny"]) {
      assert.equal((await call(action,[item.plugin,digest])).code,400);
      assert.equal((await call(action,[item.plugin,digest,"bad"])).code,400);
      await call(action,[item.plugin,digest,catalog]);
      assert.deepEqual(calls.at(-1).argv.slice(-2),["--source-id",catalog]);
    }
    for (const action of ["plugin-tools-on","plugin-tools-global"]) {
      await call(action,[item.plugin,digest,catalog]);
      assert.deepEqual(calls.at(-1).argv.slice(-2),["--tool-sha256",catalog]);
      assert.equal((await call(action,[item.plugin,digest,"--debug"])).code,400);
    }
    assert.equal((await call("plugin-tools-off",[item.plugin,digest,catalog])).code,400);
    await call("plugin-approve",[item.plugin,digest,"accept-risk"]);
    assert.equal(calls.at(-1).argv.at(-1),"--accept-risk");
    await call("plugin-approve",[item.plugin,digest,"alias-verified-risk"]);
    assert.deepEqual(calls.at(-1).argv.slice(-2),["--accept-risk","--alias-verified"]);
    await call("plugin-approve",[item.plugin,digest,"alias-verified"]);
    assert.equal(calls.at(-1).argv.at(-1),"--alias-verified");
    output={ok:false,message:"请先关闭核心"};
    assert.equal((await call("plugin-revoke",[item.plugin,digest])).error,"请先关闭核心");
    output={reviews:[{...item,status:"installed",tools:["weather"],owner_tools:true,link_dialog_available:true,link_dialog_enabled:false}]};
    const installed=(await call("plugin-reviews")).reviews[0];
    assert.deepEqual([...installed.tools],["weather"]);
    assert.equal(installed.owner_tools,true);
    assert.equal(installed.link_dialog_available,true);
    assert.equal(installed.link_dialog_enabled,false);
    output={reviews:[{...item,tool_scope:"global",review_level:"notice",warnings:["两套记忆可能重复记录"],tool_sha256:catalog}]};
    const notice=(await call("plugin-reviews")).reviews[0];
    assert.equal(notice.tool_scope,"global");
    assert.deepEqual([...notice.warnings],["两套记忆可能重复记录"]);
    assert.equal(notice.tool_sha256,catalog);
    assert.equal(notice.review_level,"notice");
    const advice={guided_advice:true,impact_summary:"可能影响聊天。",approval_summary:"继续安装。",risk_notes:["聊天"],risk_override:true};
    output={reviews:[{...item,...advice}]};
    const reviewed=(await call("plugin-reviews")).reviews[0];
    for (const key of Object.keys(advice)) assert.deepEqual(JSON.parse(JSON.stringify(reviewed[key])),advice[key]);
    for (const invalid of [{guided_advice:1},{impact_summary:{}},{approval_summary:false},{risk_notes:[3]},{risk_override:"yes"},{link_dialog_available:"yes"},{link_dialog_enabled:1},{warnings:[false]},{tool_sha256:"bad"},{tool_scope:"all"},{review_level:false},{display_name:1},{author:[]},{suggestion:{}},{capabilities:[null]},{tools:[false]},{tools:"weather"},{owner_tools:"false"}]) {
      output={reviews:[{...item,...invalid}]};
      assert.equal((await call("plugin-reviews")).code,503);
    }
    output={reviews:[{...item,can_approve:"true"}]};
    assert.equal((await call("plugin-reviews")).code,503);
  });

  test("DSH plugin UI separates analysis, verified approval and revocation " + index, async () => {
    const calls=[], state=[];
    let cursor=0, row=item, denied=false;
    const older = {...item,sha256:"1".repeat(64),status:"installed",can_analyze:false,can_approve:false,
      can_revoke:true,requires_alias_verification:false,analysis:"旧包分析",issues:[],adaptations:[]};
    const renderPanel = runInNewContext(client.slice(client.indexOf("function PluginReviews("),client.indexOf("function ChatPanel("))
      + ";PluginReviews", {
      h, Card:"card", display,
      label:(title,node)=>h("label",null,title,node),
      pick:(choices,value,change,props)=>h("select",{...props,value,change},...choices.map(([k,v])=>h("option",{value:k},v))),
      endpoint:"settings", useEffect(){}, useRef:()=>({current:false}),
      useState(initial) {
        const i=cursor++;
        if (!(i in state)) state[i]=initial;
        return [state[i],v=>{state[i]=v;}];
      },
      async api(url,body) {
        calls.push(JSON.parse(JSON.stringify(body)));
        if (denied===true||denied===body.action) throw new Error("包已变化");
        if (body.action==="plugin-reviews") {
          return {reviews:row.status==="installed"?[row]:[row,older]};
        }
        return {message:"已完成"};
      },
    });
    function draw() {
      cursor=0;
      const tree=renderPanel({});
      const nodes=[];
      function visit(node) {
        if (!node?.tag) return;
        nodes.push(node);
        for (const child of node.children) visit(child);
      }
      visit(tree);
      return {tree, nodes, button:label=>nodes.find(n=>n.tag==="button"&&n.children[0]===label)?.props};
    }
    const refresh=()=>draw().tree.props.action.props.onClick();
    await refresh();
    assert.deepEqual(calls,[{section:"host",action:"plugin-reviews",values:[]}]);
    for (const detail of [item.analysis,item.issues[0],item.permissions[0],item.display_name,item.author])
      assert.ok(draw().nodes.some(n=>n.children.includes(detail)));
    const text=n=>typeof n==="string"?n:(n?.children||[]).map(text).join("");
    const copy=()=>text(draw().tree);
    for (const phrase of ["指令重名","/hello 已经在用。新插件的这条指令自动改为 /demo_hello",
                          "/查询 已经在用。新插件的这条指令自动改为 /demo_查询","批准后自动继续安装","没做过这些检查请勿勾选"])
      assert.ok(copy().includes(phrase),phrase);
    assert.ok(!copy().includes(digest) && !copy().includes(item.plugin) && !copy().includes("SHA-256"));
    const cards=draw().nodes.filter(n=>n.tag==="details"&&n.props.className==="fb-tile");
    assert.deepEqual(cards.map(n=>n.props.key),[item.plugin+digest,item.plugin+older.sha256]);
    assert.deepEqual(cards.map(n=>n.props["data-status"]),["pending","installed"]);
    assert.equal(draw().nodes.filter(n=>n.tag==="input"&&n.props.type==="checkbox").length,1);
    assert.ok(draw().nodes.some(n=>n.children.includes(older.analysis)));
    assert.equal(draw().button("批准此插件包").disabled,true);
    assert.equal(draw().button("撤销批准"),undefined);
    await draw().button("用 DeepSeek Harness 分析").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-analyze",values:[item.plugin,digest]});
    await draw().button("撤销并隔离插件").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-revoke",values:[item.plugin,older.sha256]});
    draw().nodes.find(n=>n.tag==="input"&&n.props.type==="checkbox").props.onChange({target:{checked:true}});
    assert.equal(draw().button("批准此插件包").disabled,false);
    row={...item,status:"approved",can_approve:false,can_revoke:true};
    await draw().button("批准此插件包").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-approve",values:[item.plugin,digest,"alias-verified"]});
    assert.equal(draw().button("批准此插件包"),undefined);
    assert.ok(draw().button("撤销并隔离插件"));
    await draw().button("撤销批准").onClick();
    assert.deepEqual(calls.at(-2).values,[item.plugin,digest]);
    row={...item,adaptations:["hello → demo_hello","未提供新指令"]};
    await refresh();
    assert.match(copy(),/无法核对指令改名方案/);
    assert.equal(draw().button("批准此插件包").disabled,true);
    assert.equal(draw().nodes.filter(n=>n.tag==="input"&&n.props.type==="checkbox").length,0);
    row={...item,requires_alias_verification:false,adaptations:[]};
    await refresh();
    assert.match(copy(),/无需更改插件/);
    row={...row,capabilities:["get_msg","get_forward_msg","send_message","create_task","session_provider","set_group_card","set_qq_profile","direct_delivery"],
         suggestion:"先限定测试群。",issues:["读取转发内容 (get_forward_msg × 1)"]};
    await refresh();
    assert.match(copy(),/可以读取历史消息和合并转发/);
    assert.match(copy(),/切换当前会话使用的模型.*修改群名片.*修改 QQ 账号资料.*通过聊天平台直接发送消息/);
    assert.match(copy(),/不会自动执行.*先限定测试群/);
    assert.ok(draw().nodes.some(n=>n.tag==="details"&&!n.props.open&&text(n).includes("get_forward_msg")));
    assert.doesNotMatch(copy(),/插件会转发|发送一条/);
    assert.doesNotMatch(copy(),/原插件继续发送|指令确实重名/);
    await draw().button("批准此插件包").onClick();
    assert.deepEqual(calls.at(-2).values,[item.plugin,digest]);
    const mainCopy=()=>text(draw().nodes.find(n=>n.tag==="details"&&n.props.className==="fb-tile")).split("检查详情")[0];
    assert.doesNotMatch(mainCopy(),/先限定测试群/);
    const original=row;
    row={...row,review_level:"confirm",risk_override:true,risk_notes:["共享模块"],guided_advice:true,
      impact_summary:"群聊提醒可能收不到。",approval_summary:"安装后会启用新的群聊提醒。"};
    await refresh();
    assert.match(mainCopy(),/哪些功能可能受影响.*群聊提醒可能收不到.*批准后会发生什么.*启用新的群聊提醒.*暂不批准.*不会安装.*不会自动执行.*先限定测试群/);
    assert.doesNotMatch(mainCopy(),/共享模块|无需更改插件|请确认是否接受上述调整/);
    assert.equal(draw().button("拒绝并清除申请"),undefined);
    row={...row,high_risk:true,can_revoke:true};
    await refresh();
    assert.equal(draw().button("拒绝并清除申请"),undefined);
    row={...row,can_revoke:false};
    await refresh();
    assert.match(mainCopy(),/已拒绝自动安装.*自行承担/);
    assert.match(copy(),/不会卸载已安装的插件/);
    denied="plugin-reject";
    await draw().button("拒绝并清除申请").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-reject",values:[item.plugin,digest]});
    assert.equal(calls.at(-1).action,"plugin-reviews");
    assert.match(copy(),/包已变化.*已重新读取当前状态/);
    assert.equal(draw().button("拒绝并清除申请").disabled,false);
    denied=false;
    const highRisk=row;
    row={...older,high_risk:true};
    await draw().button("拒绝并清除申请").onClick();
    assert.equal(calls.at(-1).action,"plugin-reviews");
    assert.equal(draw().button("拒绝并清除申请"),undefined);
    assert.match(copy(),/旧包分析/);
    row=highRisk;
    await refresh();
    denied="plugin-approve";
    await draw().button("我已了解风险，仍要安装").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-approve",values:[item.plugin,digest,"accept-risk"]});
    assert.equal(calls.at(-1).action,"plugin-reviews");
    assert.match(copy(),/包已变化.*已重新读取当前状态/);
    assert.equal(draw().button("我已了解风险，仍要安装").disabled,false);
    denied=false;
    assert.equal(copy().split("先限定测试群").length,2);
    row={...row,guided_advice:false};
    await refresh();
    assert.match(mainCopy(),/共享模块.*批准后自动继续安装/);
    assert.doesNotMatch(mainCopy(),/先限定测试群|启用新的群聊提醒/);
    row=original;
    const priorRow=row;
    const token="f".repeat(64);
    row={...row,review_level:"confirm",source_id:token,can_analyze:false,can_revoke:true,
      requires_alias_verification:false,adaptations:["批准后仅发送 main.py 中的路径声明。"]};
    await refresh();
    assert.ok(!draw().button("批准此插件包"));
    assert.ok(!copy().includes(token));
    assert.match(copy(),/仅发送 main.py/);
    await draw().button("批准适配并安装").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-adapt",values:[item.plugin,digest,token]});
    row={...row,draft_only:true,adaptations:["只发送选中的源码文件","main.py"]};
    await refresh();
    assert.ok(!draw().button("批准适配并安装"));
    assert.match(copy(),/批准后只生成草稿/);
    await draw().button("拒绝本次申请").onClick();
    assert.equal(calls.at(-2).action,"plugin-draft-deny");
    await draw().button("继续生成旧版申请的草稿").onClick();
    assert.equal(calls.at(-2).action,"plugin-draft-allow");
    row={...priorRow,review_level:"notice",adaptations:["hello → hello1"]};
    await refresh();
    assert.match(copy(),/无需手动批准/);
    assert.match(copy(),/插件功能提醒/);
    assert.doesNotMatch(copy(),/需要你确认的影响/);
    assert.equal(draw().button("批准此插件包"),undefined);
    row={...row,review_level:"blocked",analysis:"依赖不兼容"};
    await refresh();
    assert.ok(draw().nodes.some(n=>n.props?.role==="alert"&&n.children.includes("依赖不兼容")));
    assert.equal(draw().button("批准此插件包"),undefined);
    row={...row,review_level:"confirm",adaptations:["hello → hello1","独立面板只允许本机访问。"],analysis:"独立面板需调整"};
    await refresh();
    assert.match(copy(),/自动改为 \/hello1.*安装后哪些功能会改变.*独立面板只允许本机访问.*请确认是否接受上述调整/);
    assert.equal(draw().button("批准此插件包").disabled,false);
    row={...row,warnings:["两套记忆可能重复记录","请检查插件收件人","请检查群聊范围"]};
    await refresh();
    assert.match(copy(),/有使用提醒.*两套记忆可能重复记录.*另有 1 项提醒/);
    const save=()=>draw().button("保存工具范围");
    const pickScope=()=>draw().nodes.find(n=>n.tag==="select").props;
    assert.equal(save(),undefined);
    row={...row,tools:["weather","calendar"],owner_tools:false};
    await refresh();
    assert.equal(draw().nodes.some(n=>n.tag==="select"),false);
    row={...row,status:"installed",can_analyze:false,can_approve:false,can_revoke:true};
    await refresh();
    assert.equal(draw().button("用 DeepSeek Harness 分析"),undefined);
    for (const tool of row.tools) assert.ok(draw().nodes.some(n=>n.children.includes(tool)));
    assert.equal(pickScope().value,"off");
    assert.equal(save(),undefined);
    assert.equal(draw().nodes.some(n=>n.tag==="input"&&n.props.type==="checkbox"),false);
    assert.doesNotMatch(copy(),/全局（已获准/);
    const before=calls.length;
    await pickScope().change("global");
    await pickScope().change("off");
    await pickScope().change("unknown");
    assert.equal(calls.length,before);
    row={...row,owner_tools:true};
    const change=pickScope().change;
    const saving=change("owner");
    assert.equal(pickScope().value,"owner");
    assert.match(copy(),/正在保存/);
    await change("owner");
    await saving;
    assert.equal(calls.length,before+2);
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-tools-on",values:[item.plugin,digest]});
    assert.equal(pickScope().value,"owner");
    const currentCatalog="7".repeat(64);
    row={...row,tool_scope:"owner",tool_sha256:currentCatalog};
    await refresh();
    assert.ok(!copy().includes(currentCatalog));
    assert.match(copy(),/白名单、会话和插件权限仍然有效/);
    denied="plugin-tools-global";
    await pickScope().change("global");
    assert.equal(pickScope().value,"owner");
    assert.match(copy(),/包已变化/);
    denied=false;
    row={...row,tool_scope:"global",owner_tools:false};
    await pickScope().change("global");
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-tools-global",values:[item.plugin,digest,currentCatalog]});
    assert.equal(pickScope().value,"global");
    row={...row,tool_scope:"owner"};
    await pickScope().change("owner");
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-tools-on",values:[item.plugin,digest,currentCatalog]});
    row={...row,tool_scope:"off"};
    await pickScope().change("off");
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-tools-off",values:[item.plugin,digest]});
    assert.equal(pickScope().value,"off");
    assert.equal(draw().button("批准并开启智能分流"),undefined);
    row={...row,link_dialog_available:true,link_dialog_enabled:false,status:"pending"};
    await refresh();
    assert.equal(draw().button("批准并开启智能分流"),undefined);
    row={...row,status:"installed"};
    await refresh();
    assert.ok(draw().tree.children.some(n=>n?.tag==="section" && n.children.some(c=>c?.tag==="button")));
    assert.match(copy(),/单独发送链接.*肥鱼助手回答.*手动输入插件指令/);
    assert.match(copy(),/函数名、装饰器类型和行为标签.*不会发送源码正文或聊天记录/);
    row={...row,link_dialog_enabled:true};
    await draw().button("批准并开启智能分流").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-dialog-on",values:[item.plugin,digest]});
    assert.equal(draw().button("批准并开启智能分流"),undefined);
    row={...row,link_dialog_enabled:false};
    await draw().button("撤销智能分流").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-dialog-off",values:[item.plugin,digest]});
    assert.equal(draw().button("撤销智能分流"),undefined);
    draw().button("反馈插件问题").onClick();
    const describe=()=>draw().nodes.find(n=>n.tag==="textarea").props;
    const submit=()=>draw().button("提交问题并排查");
    assert.equal(submit().disabled,true);
    describe().onChange({target:{value:"只看到卡片"}});
    await submit().onClick();
    assert.deepEqual(calls.at(-2).values,["","","只看到卡片"]);
    assert.equal(describe().value,"");
    const selector=draw().nodes.find(n=>n.tag==="select").props;
    selector.change(item.plugin+"-"+digest);
    describe().onChange({target:{value:"没有回答问题"}});
    await submit().onClick();
    assert.deepEqual(calls.at(-2).values,[item.plugin,digest,"没有回答问题"]);
    const id="2".repeat(64);
    for (const status of ["source","proposal","active","native","conflict","existing","uncertain"]) {
      row={...row,feedback:{id,status,summary:"分析结果",impact:"说明影响",tests:["测试结果"],files:["main.py"]}};
      await refresh();
      assert.match(copy(),/分析结果.*说明影响.*测试结果/);
      assert.ok(!copy().includes(id));
      assert.equal(!!draw().button("重试排查"),status==="source");
      assert.equal(!!draw().button("批准并启用此方案"),status==="proposal");
      if (status==="source") {
        assert.match(copy(),/main\.py/);
        await draw().button("重试排查").onClick();
        assert.equal(calls.at(-2).action,"plugin-feedback-source");
      }
      if (status==="proposal") {
        await draw().button("批准并启用此方案").onClick();
        assert.equal(calls.at(-2).action,"plugin-feedback-apply");
      }
      if (status==="active") {
        describe().onChange({target:{value:"再申请"}});
        assert.ok(submit().disabled);
        await draw().button("撤销此适配").onClick();
        assert.equal(calls.at(-2).action,"plugin-feedback-dismiss");
        assert.deepEqual(calls.at(-2).values,[item.plugin,digest,id]);
      }
    }
    const installed=row;
    row={...item,feedback:{id,status:"proposal",summary:"调整",impact:"影响",files:[],tests:[]}};
    await refresh();
    assert.match(copy(),/批准适配不会批准安装/);
    assert.match(copy(),/待审核.*已安装/);
    assert.ok(!copy().includes(digest));
    assert.ok(!copy().includes(item.plugin));
    assert.ok(!copy().includes(older.sha256));
    await draw().button("拒绝此方案").onClick();
    assert.deepEqual(calls.at(-2),{section:"host",action:"plugin-feedback-dismiss",values:[item.plugin,digest,id]});
    row={...item,sha256:"f".repeat(64)};
    await refresh();
    assert.ok(submit().disabled);
    const count=calls.length;
    await submit().onClick();
    assert.equal(calls.length,count);
    row=installed;
    await refresh();
    denied=true;
    await draw().button("撤销并隔离插件").onClick();
    assert.equal(calls.at(-2).action,"plugin-revoke");
    assert.equal(calls.at(-1).action,"plugin-reviews");
    assert.match(copy(),/包已变化.*上次的审核列表/);
    assert.equal(draw().button("撤销并隔离插件").disabled,true);
    const staleCount=calls.length;
    await draw().button("撤销并隔离插件").onClick();
    assert.equal(calls.length,staleCount);
    denied=false;
    await refresh();
    assert.equal(draw().button("撤销并隔离插件").disabled,false);
    assert.doesNotMatch(copy(),/上次的审核列表/);
  });
}

test("global commands, private opt-out and mode transitions reflect distinct saved values", () => {
  const card = runInNewContext(
    source.slice(toggleStart, source.indexOf("\n    }", toggleStart) + 6)
    + source.slice(source.indexOf("function CommandsCard("), source.indexOf("function ChatPanel("))
    + ";CommandsCard", {h, Card: "card"}
  );
  const actions = [];
  const show = (usageMode, global, owner) => card({
    usageMode, state: {features: {naturalcommand: true}, commands: {global, owner}},
    submit: (...args) => actions.push(args)
  });
  const daily = show("daily", false, false);
  assert.equal(daily.props.action.props["aria-checked"], true);
  assert.equal(daily.props.action.props.disabled, true);
  const developer = show("developer", false, false);
  assert.equal(developer.props.action.props["aria-checked"], false);
  developer.props.action.props.onClick();
  const globalOnly = show("developer", true, false);
  assert.equal(globalOnly.props.action.props["aria-checked"], true);
  assert.match(globalOnly.children[0].children[0].children[0], /主人私聊已单独关闭/);
  globalOnly.children[0].children[1].props.onClick();
  assert.deepEqual(actions, [["chat", "commands-on"], ["chat", "owner-commands-on"]]);
  assert.match(show("developer", true, true).children[0].children[0], /主人私聊已开启/);
});
