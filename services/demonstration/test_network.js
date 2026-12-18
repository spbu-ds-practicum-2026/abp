const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

const elements = {};
const context = vm.createContext({
  document: {
    getElementById(id) {
      return elements[id] ??= {dataset: {}, classList: {toggle() {}}, querySelector() {}};
    },
  },
});
for (const file of ["graph", "network"]) {
  vm.runInContext(fs.readFileSync(__dirname + "/static/" + file + ".js", "utf8"), context);
}

test("ignore discovery-only addresses, deduplicate sessions and aliases", () => {
  const local = [{id: "A", address: "a", identity: "alias", connections: [{address: "b"}]}];
  const reports = [
    {id: "B", address: "b", online: true, sessions: ["alias", "c"], peers: ["d"]},
    {id: "E", address: "e", online: false, sessions: ["f"]},
  ];
  const graph = context.topology(local, reports);
  assert.deepEqual([...graph.nodes.keys()], ["a", "b", "c"]);
  assert.equal(JSON.stringify(graph.edges), '[["a","b"],["b","c"]]');
});

test("render telemetry without local nodes, escape labels and clear stale nodes", () => {
  const reports = [{id: "<script>", address: "", online: true, peers: ["seed"]}];
  assert.equal(context.drawNetwork([], reports), 1);
  assert.match(elements.networkStage.innerHTML, /&lt;script&gt;/);
  assert.doesNotMatch(elements.networkStage.innerHTML, /<line |<script>/);
  assert.equal(context.drawNetwork([], []), 0);
  assert.match(elements.networkStage.textContent, /Нет активных нод/);
});
