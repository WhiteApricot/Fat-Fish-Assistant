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
  const page = render(settingsPage, {}, ["schedules", {state: {settings: {recommend: settings}, status: {}}}]);
  const row = nodes(page).find(node => node.props?.section === "recommend");
  const requests = [];
  const props = {...row.props, submit: async (...args) => {
    requests.push(JSON.parse(JSON.stringify(args)));
    return true;
  }};
  const draft = [];
  return {render: () => render(row.type, props, draft), requests};
}

test("an all-day recommendation keeps its route and quota when switching modes", async () => {
  const form = recommendationForm({
    enabled: true, permanent: true, timezone: "UTC", starts: "00:00", stops: "24:00",
    channel: "bilibili_dm", quota: 4,
  });
  let tree = form.render();
  assert.equal(field(tree, "允许时段").props.value, "all");
  assert.equal(field(tree, "送达方式").props.value, "bilibili_dm");
  assert.equal(field(tree, "每日最多推荐").props.value, "4");
  assert.equal(field(tree, "每日最多推荐").props.max, 10);
  assert.ok(!field(tree, "送达方式").props.disabled);
  assert.deepEqual(field(tree, "送达方式").children.map(option => option.props.value),
    ["here", "qq", "lark", "bilibili_dm", "bilibili_mention"]);
  change(field(tree, "执行方式"), "at");
  tree = form.render();
  assert.equal(field(tree, "送达方式").props.value, "bilibili_dm");
  change(field(tree, "送达方式"), "bilibili_mention");
  change(field(form.render(), "每日最多推荐"), "3");
  change(field(form.render(), "执行方式"), "window");
  tree = form.render();
  assert.equal(field(tree, "送达方式").props.value, "bilibili_mention");
  await submit(tree);
  assert.deepEqual(form.requests, [["recommend", "on", ["UTC", "00:00", "24:00", "permanent", "bilibili_mention", "3"]]]);
});

test("old point settings default to one and reject an out-of-range quota", async () => {
  const form = recommendationForm({enabled: true, permanent: true, timezone: "UTC", at: "20:40"});
  let tree = form.render();
  assert.equal(field(tree, "每日最多推荐").props.value, "1");
  assert.equal(field(tree, "送达方式").props.value, "here");
  change(field(tree, "每日最多推荐"), "11");
  await submit(form.render());
  assert.deepEqual(form.requests, []);
  change(field(form.render(), "每日最多推荐"), "2");
  change(field(form.render(), "送达方式"), "bilibili_dm");
  await submit(form.render());
  assert.deepEqual(form.requests, [["recommend", "at", ["UTC", "20:40", "permanent", "bilibili_dm", "2"]]]);
});
