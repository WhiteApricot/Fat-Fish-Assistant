import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInNewContext} from "node:vm";
import {healthView} from "../examples/dsh/ffa-bilibili-settings/server.mjs";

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
