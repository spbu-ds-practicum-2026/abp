const assert = require("node:assert/strict");
const test = require("node:test");
const models = import("./frontend/src/network.js");
const activities = import("./frontend/src/activity.js");

test("ignore discovery-only addresses, deduplicate sessions and aliases", async () => {
  const { topology } = await models;
  const local = [{id: "A", address: "a", identity: "alias", connections: [{address: "b"}]}];
  const reports = [
    {id: "B", address: "b", online: true, sessions: ["alias", "c"], peers: ["d"]},
    {id: "E", address: "e", online: false, sessions: ["f"]},
  ];
  const graph = topology(local, reports);
  assert.deepEqual([...graph.nodes.keys()], ["a", "b", "c"]);
  assert.deepEqual(graph.edges, [["a", "b"], ["b", "c"]]);
});

test("show active telemetry peers even without local nodes", async () => {
  const { liveGraph } = await models;
  const reports = [{id: "Remote", address: "", online: true, peers: ["seed"]}];
  const graph = liveGraph({nodes: []}, reports);
  assert.equal(graph.items.length, 1);
  assert.equal(graph.items[0].name, "Remote");
  assert.equal(graph.links.length, 0);
  assert.equal(liveGraph({nodes: []}, [{...reports[0], online: false}]).items.length, 0);
});

test("include local storage and only link a miner after observed activity", async () => {
  const { liveGraph } = await models;
  const node = {id: "A", address: "a", connections: [], mining: "m", shard: "s"};
  const ready = liveGraph({nodes: [node]}, [], "wallet");
  assert.deepEqual(ready.items.map(item => item.type), ["node", "client", "shard"]);
  assert.deepEqual(ready.links.map(link => link.type), ["shard", "client"]);
  const active = liveGraph({nodes: [{...node, miner_active: true}]}, []);
  assert.deepEqual(active.links.map(link => link.type), ["shard", "miner"]);
});

test("visual activity distinguishes payloads and leaves heartbeat traffic quiet", async () => {
  const { describeActivity } = await activities;
  assert.equal(describeActivity("heartbeat", "info"), null);
  assert.equal(describeActivity("heartbeat_ack", "info"), null);
  assert.equal(describeActivity("push_tx", "info").mark, "tx");
  assert.equal(describeActivity("push_block", "info").mark, "block");
  assert.equal(describeActivity("PutBlock", "info").tag, "WRITE");
  assert.equal(describeActivity("GetBlock", "info").tag, "READ");
  assert.equal(describeActivity("PutBlock", "warn").mark, "alert");
});


test("show canonical addresses per node without inventing a connected client", async () => {
  const { liveGraph, scenarioGraph } = await models;
  const node = {id: "A", address: "a", connections: [], chain_addresses: {abc: "12"}};
  const graph = liveGraph({nodes: [node]}, []);
  assert.equal(graph.items.some(item => item.id === "client:wallet"), false);
  assert.deepEqual(graph.items.find(item => item.id === "wallet:abc").data.balances, {A: "12"});
  assert.ok(graph.links.some(link => link.dst === "wallet:abc" && link.src === "a"));
  const lab = scenarioGraph({nodes: {N1: {height: 0, blocks: [], online: [], balances: {}}}, links: [], addresses: {A: "abc", D: "def"}}, null, null);
  assert.ok(lab.items.some(item => item.id === "wallet:D"));
});
