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

  const named = liveGraph(
    {nodes: [{id: "Node 1", address: "127.0.0.1:6101", identity: "aaa", connections: [{address: "seed:6001", peer_id: "bbb", name: "Moscow Seed"}]}]},
    [
      {id: "bbb", name: "Moscow Seed", address: "seed:6001", online: true, sessions: ["aaa", "ccc"]},
      {id: "ccc", name: "Laptop", address: "", online: true, sessions: ["bbb"]},
    ],
  );
  const byId = new Map(named.items.filter(i => i.type === "node").map(i => [i.id, i]));
  assert.equal(byId.get("seed:6001").name, "Moscow Seed");
  assert.equal(byId.get("id:ccc").name, "Laptop");
  assert.equal(named.links.filter(l => l.type === "p2p").length, 2);
});

test("include local storage and miners with active/idle state and remote telemetry components", async () => {
  const { liveGraph, graphPositions } = await models;
  const node = {
    id: "A",
    address: "a",
    connections: [],
    mining: "m",
    shard: "s",
    shards: [{ endpoint: "s", segments: ["0–1023"], blocks: 3, writes: 3, reads: 1, last_op: "PutBlock", last_height: 2 }],
  };
  const ready = liveGraph({ nodes: [node] }, [], "wallet");
  assert.deepEqual(ready.items.map(item => item.type), ["node", "client", "shard", "miner"]);
  assert.deepEqual(ready.links.map(link => link.type), ["shard", "miner", "client"]);
  assert.equal(ready.items.find(item => item.type === "miner").idle, true);
  assert.match(ready.items.find(item => item.type === "shard").note, /Блоков: 3/);

  const active = liveGraph({
    nodes: [{ ...node, miner_active: true, miner: { endpoint: "m", active: true, submitted: 2, last_height: 5 } }],
  }, [
    {
      id: "Remote",
      address: "r",
      online: true,
      shards: [{ endpoint: "rs", segments: ["0–1023"], blocks: 4 }],
      miner: { active: true, submitted: 1, last_height: 4 },
    },
  ]);
  const localMiner = active.items.find(item => item.id === "miner:1");
  assert.equal(localMiner.idle, false);
  assert.match(localMiner.note, /#5/);
  assert.ok(active.items.some(item => item.id === "shard:r:rs"));
  assert.ok(active.items.some(item => item.id === "miner:r"));

  const pos = graphPositions(active.items, false);
  assert.ok(pos.get("miner:1").y < pos.get("a").y);
  assert.ok(pos.get("shard:1").y > pos.get("a").y);
  assert.equal(pos.get("miner:1").x, pos.get("a").x);
});

test("visual activity distinguishes payloads and leaves heartbeat traffic quiet", async () => {
  const { describeActivity } = await activities;
  assert.equal(describeActivity("heartbeat", "info"), null);
  assert.equal(describeActivity("heartbeat_ack", "info"), null);
  assert.equal(describeActivity("push_tx", "info").mark, "tx");
  assert.equal(describeActivity("push_block", "info").mark, "block");
  assert.equal(describeActivity("PutBlock", "info").tag, "WRITE");
  assert.equal(describeActivity("GetBlock", "info").tag, "READ");
  assert.equal(describeActivity("blocks", "info").tag, "BLOCKS");
  assert.equal(describeActivity("PutBlock", "warn").mark, "alert");
});


test("buildChainTree renders canonical spine, fork lanes, and competing tips", async () => {
  const { buildChainTree } = await models;
  const g = "0".repeat(63) + "1";
  const a1 = "a".repeat(64);
  const a2 = "b".repeat(64);
  const f1 = "c".repeat(64);
  const sources = [
    {
      id: "n1",
      name: "Node 1",
      height: 2,
      tip: a2,
      blocks: [
        { height: 0, hash: g, prev_hash: null, main: true, shard: "s1" },
        { height: 1, hash: a1, prev_hash: g, main: true, shard: "s1" },
        { height: 2, hash: a2, prev_hash: a1, main: true, shard: "s1" },
        { height: 1, hash: f1, prev_hash: g, main: false, shard: "s1" },
      ],
    },
    {
      id: "n2",
      name: "Node 2",
      height: 1,
      tip: f1,
      blocks: [
        { height: 0, hash: g, prev_hash: null, main: true, shard: "s2" },
        { height: 1, hash: f1, prev_hash: g, main: true, shard: "s2" },
      ],
    },
  ];
  const merged = buildChainTree(sources, "all", false);
  assert.equal(merged.stats.total, 4);
  assert.equal(merged.stats.canonical, 3);
  assert.equal(merged.stats.forks, 1);
  assert.equal(merged.stats.competingTips, 2);
  const mainBlock = merged.nodes.find(n => n.hash === a1);
  const forkBlock = merged.nodes.find(n => n.hash === f1);
  assert.equal(mainBlock.lane, 0);
  assert.equal(forkBlock.lane, 1);
  assert.deepEqual(forkBlock.tips, ["Node 2"]);
  assert.ok(merged.edges.some(e => e.from === g && e.to === f1 && e.fork));

  const focused = buildChainTree(sources, "all", true);
  assert.equal(focused.nodes.some(n => n.hash === a2), false);
  assert.equal(focused.nodes.some(n => n.hash === f1), true);
  assert.equal(focused.nodes.some(n => n.hash === g), true);
});


test("show tips from reports without blocks and merge later block details", async () => {
  const { buildChainTree } = await models;
  const parent = "a".repeat(64), tip = "b".repeat(64), other = "c".repeat(64);
  const sources = [
    { id: "old", name: "Old node", height: 2, tip, blocks: [] },
    { id: "full", name: "Full node", height: 2, tip, blocks: [
      { hash: parent, height: 1, main: true },
      { hash: tip, height: 2, prev_hash: parent, main: true },
    ] },
    { id: "remote", name: "Remote", height: 3, tip: other },
  ];
  const tree = buildChainTree(sources);
  assert.deepEqual(tree.nodes.find(node => node.hash === tip).tips, ["Old node", "Full node"]);
  assert.deepEqual(tree.nodes.find(node => node.hash === other).tips, ["Remote"]);
  assert.ok(tree.edges.some(edge => edge.from === parent && edge.to === tip));
  assert.equal(tree.nodes.find(node => node.hash === tip).main, true);
  assert.equal(buildChainTree(sources, "old").nodes[0].hash, tip);
  const duplicateNames = buildChainTree([
    { id: "one", name: "Node", height: 2, tip },
    { id: "two", name: "Node", height: 2, tip },
  ]);
  assert.deepEqual(duplicateNames.nodes[0].tips, ["Node (one)", "Node (two)"]);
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
