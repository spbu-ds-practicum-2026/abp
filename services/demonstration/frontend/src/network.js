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

function formatShardNote(shard) {
  const parts = [];
  if (Number.isFinite(shard.blocks)) parts.push("Блоков: " + shard.blocks);
  if (shard.segments?.length) parts.push(shard.segments.slice(-2).join(", "));
  const ops = [];
  if (shard.writes) ops.push("W:" + shard.writes);
  if (shard.reads) ops.push("R:" + shard.reads);
  if (ops.length) parts.push(ops.join(" "));
  return parts.length ? parts.join(" · ") : "Хранилище";
}

function formatMinerNote(miner) {
  if (!miner) return "Ожидает gRPC";
  if (miner.active) {
    const parts = ["Активен"];
    if (miner.last_height != null) parts.push("#" + miner.last_height);
    if (miner.submitted) parts.push("добыто " + miner.submitted);
    return parts.join(" · ");
  }
  if (miner.submitted) return "Ожидает · добыто " + miner.submitted;
  return "Ожидает майнера";
}

export function liveGraph(live, reports, wallet) {
  const { nodes, edges } = topology(live.nodes, reports);
  const items = [...nodes].map(([id, n]) => ({
    id, name: n.id, type: "node",
    note: n.height == null ? "P2P-пир" : "Блок #" + n.height + (n.mempool ? " · пул " + n.mempool : ""),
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
  const localIds = new Set();
  for (const [offset, node] of live.nodes.entries()) {
    localIds.add(node.address);
    const i = node.index ?? offset + 1;
    const shardList = node.shards?.length
      ? node.shards
      : node.shard
        ? [{ endpoint: node.shard, segments: [], blocks: null, writes: 0, reads: 0 }]
        : [];
    shardList.forEach((s, idx) => {
      const shardId = idx === 0 ? "shard:" + i : "shard:" + i + ":" + (idx + 1);
      const label = shardList.length > 1 ? "Шард " + i + String.fromCharCode(65 + idx) : "Шард " + i;
      items.push({
        id: shardId, owner: node.address, type: "shard", name: label,
        note: formatShardNote(s),
        meta: s.last_op ? (s.last_op === "PutBlock" ? "WRITE" : "READ") + (s.last_height != null ? " #" + s.last_height : "") : "",
        data: { ...s, node: node.id },
      });
      links.push({ src: node.address, dst: shardId, type: "shard" });
    });
    if (node.mining || node.miner || node.miner_active) {
      const minerId = "miner:" + i;
      const minerInfo = node.miner || {
        endpoint: node.mining,
        active: Boolean(node.miner_active),
        templates: 0,
        submitted: 0,
        last_height: null,
      };
      const idle = !minerInfo.active;
      items.push({
        id: minerId, owner: node.address, type: "miner", name: "Майнер " + i,
        note: formatMinerNote(minerInfo),
        idle,
        meta: minerInfo.active ? "PoW" : "IDLE",
        data: { ...minerInfo, endpoint: minerInfo.endpoint || node.mining, node: node.id },
      });
      links.push({ src: minerId, dst: node.address, type: "miner", idle });
    }
  }
  const aliases = new Map(live.nodes.map(n => [n.identity, n.address]));
  for (const report of reports || []) {
    if (!report.online) continue;
    const nodeId = aliases.get(report.address) || report.address || "id:" + report.id;
    if (localIds.has(nodeId) || !nodes.has(nodeId)) continue;
    for (const [idx, s] of (report.shards || []).entries()) {
      const shardId = "shard:" + nodeId + ":" + s.endpoint;
      items.push({
        id: shardId, owner: nodeId, type: "shard",
        name: "Шард " + report.id + (report.shards.length > 1 ? " #" + (idx + 1) : ""),
        note: formatShardNote(s),
        meta: s.last_op ? (s.last_op === "PutBlock" ? "WRITE" : "READ") + (s.last_height != null ? " #" + s.last_height : "") : "",
        data: { ...s, node: report.id },
      });
      links.push({ src: nodeId, dst: shardId, type: "shard" });
    }
    if (report.miner) {
      const minerId = "miner:" + nodeId;
      const idle = !report.miner.active;
      items.push({
        id: minerId, owner: nodeId, type: "miner", name: "Майнер " + report.id,
        note: formatMinerNote(report.miner),
        idle,
        meta: report.miner.active ? "PoW" : "IDLE",
        data: { ...report.miner, node: report.id },
      });
      links.push({ src: minerId, dst: nodeId, type: "miner", idle });
    }
  }
  if (live.nodes.length && wallet) {
    links.push({ src: "client:wallet", dst: live.nodes[0].address, type: "client" });
  }
  return { items, links };
}

export function scenarioGraph(state, event, clientContact) {
  const nodes = state.nodes || {};
  const items = Object.entries(nodes).map(([id, n]) => ({
    id, type: "node", name: "Нода " + id.slice(1),
    note: "Блок #" + n.height + (n.pool?.length ? " · пул " + n.pool.length : ""),
    data: n,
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
      const segments = [...new Set(blocks.map(b => b.segment).filter(Boolean))];
      const mainCount = blocks.filter(b => b.main).length;
      const sideCount = blocks.length - mainCount;
      const note = offline
        ? "Недоступен"
        : "Блоков: " + blocks.length + (sideCount ? " (+" + sideCount + " бок.)" : "") +
          (segments.length ? " · " + segments.slice(-2).join(", ") : "");
      items.push({
        id: id + letter, owner: id, type: "shard", name: "Шард " + id + letter,
        note, offline,
        meta: offline ? "OFF" : segments.at(-1) || "0–1",
        data: { owner: id, shard: letter, online: !offline, blocksCount: blocks.length, segments, blocks },
      });
      links.push({ src: id, dst: id + letter, type: "shard", offline });
    }
    const miner = "M" + id.slice(1);
    if (state.addresses[miner]) {
      const reward = n.balances?.[miner] || 0;
      const mined = Math.floor(reward / 50);
      items.push({
        id: miner, owner: id, type: "miner", name: "Майнер " + miner,
        note: reward > 0 ? "Награда " + reward + " · блоков " + mined : "Proof of Work",
        meta: mined > 0 ? "×" + mined : "PoW",
        data: { address: state.addresses[miner], balance: reward, mined, node: id },
      });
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
  const topActors = items.filter(item => item.type === "client" || item.type === "wallet");
  const miners = items.filter(item => item.type === "miner");
  const shards = items.filter(item => item.type === "shard");
  if (compact) {
    let top = 0;
    for (const row of [topActors, miners, nodes, shards]) {
      if (!row.length) continue;
      row.forEach((item, index) => {
        const x = index === row.length - 1 && index % 2 === 0 ? 110 : (index % 2) * 220;
        positions.set(item.id, { x, y: top + Math.floor(index / 2) * 100 });
      });
      top += Math.ceil(row.length / 2) * 100 + 18;
    }
    return positions;
  }
  const shardsByOwner = new Map();
  for (const shard of shards) {
    const list = shardsByOwner.get(shard.owner) || [];
    list.push(shard);
    shardsByOwner.set(shard.owner, list);
  }
  const maxShardsPerNode = Math.max(1, ...[...shardsByOwner.values()].map(list => list.length));
  const cols = Math.max(1, Math.min(5, nodes.length));
  const spacing = Math.max(270, maxShardsPerNode * 224);
  const topRows = Math.ceil(topActors.length / 6);
  const minerBand = miners.length ? 115 : 0;
  const nodeTop = (topActors.length ? 40 + topRows * 96 + 24 : 40) + minerBand;

  nodes.forEach((item, index) => {
    positions.set(item.id, {
      x: (index % cols) * spacing,
      y: nodeTop + Math.floor(index / cols) * 250,
    });
  });

  const centerX = ((Math.min(nodes.length || 1, cols) - 1) * spacing) / 2;
  topActors.forEach((item, index) => {
    const rowSize = Math.min(6, topActors.length - Math.floor(index / 6) * 6);
    positions.set(item.id, {
      x: (index % 6 - (rowSize - 1) / 2) * 230 + centerX,
      y: 36 + Math.floor(index / 6) * 96,
    });
  });

  const orphanMiners = [];
  for (const miner of miners) {
    const ownerPos = positions.get(miner.owner);
    if (ownerPos) {
      positions.set(miner.id, { x: ownerPos.x, y: ownerPos.y - 108 });
    } else {
      orphanMiners.push(miner);
    }
  }
  orphanMiners.forEach((item, index) => {
    positions.set(item.id, { x: centerX + (index - (orphanMiners.length - 1) / 2) * 230, y: nodeTop - 108 });
  });

  const orphanShards = [];
  for (const [owner, list] of shardsByOwner) {
    const ownerPos = positions.get(owner);
    if (ownerPos) {
      list.forEach((shard, index) => {
        positions.set(shard.id, {
          x: ownerPos.x + (index - (list.length - 1) / 2) * 214,
          y: ownerPos.y + 118,
        });
      });
    } else {
      orphanShards.push(...list);
    }
  }
  const bottom = nodeTop + 130 + Math.max(0, Math.ceil(nodes.length / cols) - 1) * 250;
  orphanShards.forEach((item, index) => {
    positions.set(item.id, {
      x: (index - (orphanShards.length - 1) / 2) * 220 + centerX,
      y: bottom,
    });
  });
  return positions;
}
