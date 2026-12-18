// A discovery address alone is not evidence that a peer is online.
export function topology(local, reports) {
  const nodes = new Map(), edges = new Map();
  const aliases = new Map(local.map(n => [n.identity, n.address]));
  const resolve = a => aliases.get(a) || a;
  for (const n of local) nodes.set(n.address, n);
  for (const n of reports) {
    if (!n.online) continue;
    const id = resolve(n.address) || "id:" + n.id;
    if (!nodes.has(id)) nodes.set(id, n);
  }
  function connect(a, c) {
    const b = resolve(c.address);
    if (!b || a === b) return;
    if (!nodes.has(b) || (c.tip && !nodes.get(b).tip))
      nodes.set(b, { ...c, id: b });
    const pair = [a, b].sort();
    edges.set(JSON.stringify(pair), pair);
  }
  for (const n of local)
    for (const c of n.connections) connect(n.address, c);
  for (const n of reports) {
    if (!n.online) continue;
    for (const address of n.sessions || [])
      connect(resolve(n.address) || "id:" + n.id, { address });
  }
  return { nodes, edges: [...edges.values()] };
}

export function liveGraph(live, reports, wallet) {
  const { nodes, edges } = topology(live.nodes, reports);
  const items = [...nodes].map(([id, n]) => ({
    id, name: n.id, type: "node",
    note: n.height == null ? "P2P-пир" : "Блок #" + n.height,
    data: n,
  }));
  const links = edges.map(([src, dst]) => ({ src, dst, type: "p2p" }));
  if (live.nodes.length && wallet) {
    items.push({ id: "client:wallet", name: "Клиент", type: "client", note: "Кошелёк панели",
      data: { wallet } });
  }
  const addresses = new Map();
  for (const node of live.nodes) {
    for (const [address, balance] of Object.entries(node.chain_addresses || {})) {
      if (!addresses.has(address)) addresses.set(address, {});
      addresses.get(address)[node.id] = balance;
      links.push({ src: node.address, dst: "wallet:" + address, type: "wallet" });
    }
  }
  for (const [address, balances] of addresses) {
    items.push({ id: "wallet:" + address, type: "wallet", name: "Адрес " + address.slice(0, 10),
      note: "Адрес в цепочке", data: { address, balances } });
  }
  for (const [offset, node] of live.nodes.entries()) {
    const i = node.index ?? offset + 1;
    const shard = "shard:" + i, miner = "miner:" + i;
    items.push({ id: shard, owner: node.address, type: "shard", name: "Шард " + i,
      note: "Хранилище", data: { endpoint: node.shard, node: node.id } });
    if (node.miner_active) items.push({ id: miner, owner: node.address, type: "miner", name: "Майнинг " + i,
      note: node.miner_active ? "Есть активность" : "Ожидает gRPC", data: { endpoint: node.mining, node: node.id } });
    links.push({ src: node.address, dst: shard, type: "shard" });
    if (node.miner_active) links.push({ src: node.address, dst: miner, type: "miner" });
  }
  if (live.nodes.length && wallet) {
    links.push({ src: "client:wallet", dst: live.nodes[0].address, type: "client" });
  }
  return { items, links };
}

export function scenarioGraph(state, event, clientContact) {
  const nodes = state.nodes || {};
  const items = Object.entries(nodes).map(([id, n]) => ({
    id, type: "node", name: "Нода " + id.slice(1), note: "Блок #" + n.height, data: n,
  }));
  const links = [...new Map((state.links || []).map(pair => {
    const [src, dst] = [...pair].sort();
    return [src + ":" + dst, { src, dst, type: "p2p" }];
  })).values()];
  if (items.length) {
    items.push({ id: "W", type: "client", name: "Клиент", note: "Клиент сценария",
      data: {} });
    for (const [id, address] of Object.entries(state.addresses || {})) {
      if (id.startsWith("M")) continue;
      items.push({ id: "wallet:" + id, type: "wallet", name: "Кошелёк " + id,
        note: address.slice(0, 12), data: { address } });
      links.push({ src: "W", dst: "wallet:" + id, type: "wallet" });
    }
    if (nodes[clientContact]) links.push({ src: "W", dst: clientContact, type: "client" });
  }
  for (const [id, n] of Object.entries(nodes)) {
    for (const letter of ["A", "B"]) {
      const blocks = n.blocks.filter(b => b.shard === letter);
      const offline = !n.online.includes(letter);
      items.push({ id: id + letter, owner: id, type: "shard", name: "Шард " + id + letter,
        note: offline ? "Недоступен" : "Блоков · " + blocks.length, offline, data: blocks });
      links.push({ src: id, dst: id + letter, type: "shard", offline });
    }
    const miner = "M" + id.slice(1);
    if (state.addresses[miner]) {
      items.push({ id: miner, owner: id, type: "miner", name: "Майнер " + miner,
        note: "Proof of Work", data: { address: state.addresses[miner], balance: n.balances[miner] } });
      links.push({ src: miner, dst: id, type: "miner" });
    }
  }
  if (event?.src === "P" || event?.dst === "P") {
    items.push({ id: "P", type: "client", name: "Тестовый пир", note: "Кандидат блока", data: event.data });
  }
  return { items, links };
}

export function graphPositions(items, compact) {
  const positions = new Map();
  const nodes = items.filter(item => item.type === "node");
  const actors = items.filter(item => item.type === "client" || item.type === "miner" || item.type === "wallet");
  const shards = items.filter(item => item.type === "shard");
  if (compact) {
    let top = 0;
    for (const row of [actors, nodes, shards]) {
      if (!row.length) continue;
      row.forEach((item, index) => {
        const x = index === row.length - 1 && index % 2 === 0 ? 110 : (index % 2) * 220;
        positions.set(item.id, { x, y: top + Math.floor(index / 2) * 100 });
      });
      top += Math.ceil(row.length / 2) * 100 + 18;
    }
    return positions;
  }
  const cols = Math.max(1, Math.min(7, nodes.length));
  const spacing = 250;
  const actorRows = Math.ceil(actors.length / 7);
  const nodeTop = 100 + actorRows * 100;
  nodes.forEach((item, index) => {
    positions.set(item.id, { x: (index % cols) * spacing, y: nodeTop + Math.floor(index / cols) * 112 });
  });
  actors.forEach((item, index) => {
    const rowSize = Math.min(7, actors.length - Math.floor(index / 7) * 7);
    positions.set(item.id, { x: (index % 7 - (rowSize - 1) / 2) * spacing + (cols - 1) * spacing / 2,
      y: 40 + Math.floor(index / 7) * 100 });
  });
  const bottom = nodeTop + 160 + Math.max(0, Math.ceil(nodes.length / cols) - 1) * 112;
  shards.forEach((item, index) => {
    const rowSize = Math.min(8, shards.length - Math.floor(index / 8) * 8);
    positions.set(item.id, {
      x: (index % 8 - (rowSize - 1) / 2) * 220 + (cols - 1) * spacing / 2,
      y: bottom + Math.floor(index / 8) * 100,
    });
  });
  return positions;
}
