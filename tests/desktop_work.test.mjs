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
    const result = lifecycleResult(action, 0, "DESKTOP_RESULT:snow_login\r\nDESKTOP_MEMORY:unavailable\r\n");
    assert.equal(result.detail, "snow_login");
    assert.equal(result.state, "done");
    assert.match(result.memoryMessage, /长期记忆暂不可用/);
    assert.match(lifecycleResult(action, 0, "DESKTOP_MEMORY:starting").memoryMessage, /尚未就绪/);
    assert.equal(lifecycleResult(action, 0, "DESKTOP_RESULT:snow_login").memoryMessage, undefined);
    assert.equal(lifecycleResult(action, 1, "DESKTOP_MEMORY:ready").state, "failed");
  }
  assert.equal(lifecycleResult("stop", 0, "DESKTOP_MEMORY:ready").memoryMessage, undefined);
});
