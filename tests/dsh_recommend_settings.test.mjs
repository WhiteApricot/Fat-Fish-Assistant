import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = fs.readFileSync(new URL("../examples/dsh/ffa-bilibili-settings/client.js", import.meta.url), "utf8");
const nodes = node => !node || typeof node !== "object" ? [] : [node, ...node.children.flatMap(nodes)];
const field = (node, title) => nodes(node).find(child =>
  child.type === "label" && child.children[0]?.children?.[0] === title).children[1];
const change = (node, value) => node.props.onChange({target: {value}});
const submit = node => nodes(node).find(child => child.type === "form").props.onSubmit({preventDefault() {}});

function recommendationForm(settings) {
  let activeState, index = 0;
  const react = {
    createElement: (type, props, ...children) => ({type, props, children: children.flat(Infinity)}),
    useState(initial) {
      const current = index++;
      if (!(current in activeState)) activeState[current] = initial;
      const state = activeState;
      return [state[current], value => { state[current] = value; }];
    },
    useEffect() {},
    useRef: value => ({current: value}),
  };
  let settingsPage;
  vm.runInNewContext(script, {window: {__ModuleLoader__: {load({factory}) {
    factory(() => react).apply({
      effect: register => register(),
      slots: {
        inject: (_, register) => register(),
        register: ({id}, component) => {
          if (id === "ffa-bilibili-settings") settingsPage = component;
        },
      },
    });
  }}}});
  function render(component, props, state) {
    activeState = state;
    index = 0;
    return component(props);
  }
  const page = render(settingsPage, {}, ["schedules", {state: {settings: {"daily-recommendation": settings}, status: {}}}]);
  const row = nodes(page).find(node => node.props?.section === "daily-recommendation");
  const requests = [];
  const props = {...row.props, submit: async (...args) => {
    requests.push(JSON.parse(JSON.stringify(args)));
    return true;
  }};
  const draft = [];
  return {render: () => render(row.type, props, draft), requests};
}

test("an all-day recommendation keeps its route and quota when changing the allowed window", async () => {
  const form = recommendationForm({
    enabled: true, permanent: true, timezone: "UTC", starts: "00:00", stops: "24:00",
    channel: "bilibili_dm", quota: 2, videos_per_run: 3, send_quota: 14,
  });
  let tree = form.render();
  assert.equal(field(tree, "允许时段").props.value, "all");
  assert.equal(field(tree, "送达方式").props.value, "bilibili_dm");
  assert.equal(field(tree, "每日最多推荐").props.value, "14");
  assert.ok(!field(tree, "送达方式").props.disabled);
  assert.deepEqual(field(tree, "送达方式").children.map(option => option.props.value),
    ["here", "qq", "lark", "bilibili_dm", "bilibili_mention"]);
  change(field(tree, "允许时段"), "custom");
  tree = form.render();
  assert.equal(field(tree, "送达方式").props.value, "bilibili_dm");
  change(field(tree, "送达方式"), "bilibili_mention");
  change(field(form.render(), "每日最多推荐"), "13");
  change(field(form.render(), "允许时段"), "all");
  tree = form.render();
  assert.equal(field(tree, "送达方式").props.value, "bilibili_mention");
  await submit(tree);
  assert.deepEqual(form.requests, [["daily-recommendation", "on",
    ["UTC", "00:00", "24:00", "permanent", "2", "3", "bilibili_mention", "13"]]]);
});

test("a daily recommendation defaults to one delivery and rejects invalid quotas", async () => {
  const form = recommendationForm({enabled: true, permanent: true, timezone: "UTC", starts: "20:40", stops: "22:00"});
  let tree = form.render();
  assert.equal(field(tree, "每日最多推荐").props.value, "1");
  assert.equal(field(tree, "送达方式").props.value, "here");
  for (const invalid of ["0", "1.5", "9007199254740992"]) {
    change(field(form.render(), "每日最多推荐"), invalid);
    await submit(form.render());
    assert.deepEqual(form.requests, []);
  }
  change(field(form.render(), "每日最多推荐"), "2");
  change(field(form.render(), "送达方式"), "bilibili_dm");
  await submit(form.render());
  assert.deepEqual(form.requests, [["daily-recommendation", "on",
    ["UTC", "20:40", "22:00", "permanent", "2", "3", "bilibili_dm", "2"]]]);
});

test("daily recommendation explains a window shorter than five minutes per round", async () => {
  const form = recommendationForm({ enabled: true, permanent: true, timezone: "UTC", starts: "20:40", stops: "20:48",
    quota: 2, videos_per_run: 1, send_quota: 1 });
  await submit(form.render());
  assert.deepEqual(form.requests, []);
  assert.ok(nodes(form.render()).some(node => node.props?.role === "alert" && node.children[0].includes("每轮探索至少要留五分钟")));
});
