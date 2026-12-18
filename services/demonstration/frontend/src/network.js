// A discovery address alone is not evidence that a peer is online.
export function topology(local, reports) {
  const nodes = new Map(), edges = new Map();
  const aliases = new Map();
  for (const n of local) {
    nodes.set(n.address, n);
    if (n.identity) aliases.set(n.identity, n.address);
  }
  for (const n of reports || []) {
    if (!n.online) continue;
    const id = aliases.get(n.id) || (n.address && aliases.get(n.address)) || n.address || "id:" + n.id;
    aliases.set(n.id, id);
    if (n.address) aliases.set(n.address, id);
    if (!nodes.has(id)) nodes.set(id, n);
  }
  const resolve = key => aliases.get(key) || key;
  function connect(a, c) {
    const b = (c.peer_id && aliases.get(c.peer_id)) || resolve(c.address) || (c.peer_id ? "id:" + c.peer_id : null);
    if (!b || a === b) return;
    if (!nodes.has(b) || (c.tip && !nodes.get(b).tip))
      nodes.set(b, { ...c, id: c.name || c.address || b });
    const pair = [a, b].sort();
    edges.set(JSON.stringify(pair), pair);
  }
  for (const n of local)
    for (const c of n.connections) connect(n.address, c);
  for (const n of reports || []) {
    if (!n.online) continue;
    const from = aliases.get(n.id) || (n.address && aliases.get(n.address)) || n.address || "id:" + n.id;
    for (const peer of n.sessions || [])
      connect(from, { address: peer });
  }
  return { nodes, edges: [...edges.values()] };
}

function formatShardNote(shard) {
  const parts = [];
  if (Number.isFinite(shard.blocks)) {
    const forks = Number.isFinite(shard.fork_blocks) && shard.fork_blocks > 0
      ? " (+" + shard.fork_blocks + " форк)"
      : "";
    parts.push("Блоков: " + shard.blocks + forks);
  }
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
    id, name: n.name || n.id, type: "node",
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
  const aliases = new Map(live.nodes.filter(n => n.identity).map(n => [n.identity, n.address]));
  for (const report of reports || []) {
    if (!report.online) continue;
    const nodeId = aliases.get(report.id) || (report.address && aliases.get(report.address)) || report.address || "id:" + report.id;
    const label = report.name || report.id;
    if (localIds.has(nodeId) || !nodes.has(nodeId)) continue;
    for (const [idx, s] of (report.shards || []).entries()) {
      const shardId = "shard:" + nodeId + ":" + s.endpoint;
      items.push({
        id: shardId, owner: nodeId, type: "shard",
        name: "Шард " + label + (report.shards.length > 1 ? " #" + (idx + 1) : ""),
        note: formatShardNote(s),
        meta: s.last_op ? (s.last_op === "PutBlock" ? "WRITE" : "READ") + (s.last_height != null ? " #" + s.last_height : "") : "",
        data: { ...s, node: label },
      });
      links.push({ src: nodeId, dst: shardId, type: "shard" });
    }
    if (report.miner) {
      const minerId = "miner:" + nodeId;
      const idle = !report.miner.active;
      items.push({
        id: minerId, owner: nodeId, type: "miner", name: "Майнер " + label,
        note: formatMinerNote(report.miner),
        idle,
        meta: report.miner.active ? "PoW" : "IDLE",
        data: { ...report.miner, node: label },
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

export function buildChainTree(sources, selectedNode = "all", forksOnly = false) {
  const activeSources = selectedNode === "all"
    ? sources
    : sources.filter(src => src.id === selectedNode);
  const byHash = new Map();
  const tipsByHash = new Map();
  const nameCounts = new Map();
  for (const source of activeSources) {
    nameCounts.set(source.name, (nameCounts.get(source.name) || 0) + 1);
  }

  for (const source of activeSources) {
    if (source.tip) {
      const list = tipsByHash.get(source.tip) || [];
      const label = nameCounts.get(source.name) > 1 ? `${source.name} (${source.id})` : source.name;
      list.push(label);
      tipsByHash.set(source.tip, list);
    }
    const blocks = [...(source.blocks || [])];
    // Older reports may contain only a tip, or omit it from a bounded block list.
    if (source.tip && !blocks.some(block => block.hash === source.tip)) {
      blocks.push({ hash: source.tip, height: source.height, main: true });
    }
    for (const raw of blocks) {
      const hash = raw.hash;
      if (!hash) continue;
      const height = raw.height ?? raw.h ?? 0;
      const prev = raw.prev_hash ?? raw.prev ?? null;
      const normalizedPrev = prev && !/^0{64}$/.test(prev) ? prev : null;
      const existing = byHash.get(hash);
      const isMain = Boolean(raw.main);
      const txCount = raw.tx_count ?? (Array.isArray(raw.tx) ? raw.tx.length : null);
      if (!existing) {
        byHash.set(hash, {
          hash,
          height,
          prev: normalizedPrev,
          mainOn: isMain ? [source.name] : [],
          forkOn: isMain ? [] : [source.name],
          nodes: [source.name],
          localIndex: source.localIndex ?? null,
          shards: raw.shard ? [raw.shard] : [],
          segment: raw.segment || null,
          txCount,
          tx: Array.isArray(raw.tx) ? raw.tx : null,
          nonce: raw.nonce ?? null,
        });
      } else {
        if (!existing.prev && normalizedPrev) existing.prev = normalizedPrev;
        if (!existing.nodes.includes(source.name)) existing.nodes.push(source.name);
        if (isMain && !existing.mainOn.includes(source.name)) existing.mainOn.push(source.name);
        if (!isMain && !existing.forkOn.includes(source.name)) existing.forkOn.push(source.name);
        if (raw.shard && !existing.shards.includes(raw.shard)) existing.shards.push(raw.shard);
        if (existing.localIndex == null && source.localIndex != null) existing.localIndex = source.localIndex;
        if (existing.txCount == null && txCount != null) existing.txCount = txCount;
        if (!existing.tx && Array.isArray(raw.tx)) existing.tx = raw.tx;
      }
    }
  }

  // Determine the primary canonical spine for the selected view.
  const canonicalSet = new Set();
  if (selectedNode !== "all") {
    for (const item of byHash.values()) {
      if (item.mainOn.length > 0) canonicalSet.add(item.hash);
    }
  } else if (activeSources.length) {
    const primary = [...activeSources].sort((a, b) => (b.height ?? -1) - (a.height ?? -1))[0];
    let cursor = primary?.tip && byHash.has(primary.tip) ? byHash.get(primary.tip) : null;
    const visited = new Set();
    while (cursor && !visited.has(cursor.hash)) {
      visited.add(cursor.hash);
      canonicalSet.add(cursor.hash);
      cursor = cursor.prev ? byHash.get(cursor.prev) : null;
    }
    // A tip-only report cannot establish the ancestry of other blocks.
    if (!canonicalSet.size || (primary?.height > 0 && !byHash.get(primary?.tip)?.prev)) {
      for (const item of byHash.values()) {
        if (item.mainOn.length > 0) canonicalSet.add(item.hash);
      }
    }
  }

  const allItems = [...byHash.values()].map(item => {
    const tips = tipsByHash.get(item.hash) || [];
    const main = canonicalSet.has(item.hash);
    return { ...item, main, tips };
  });

  const forkHashes = new Set(allItems.filter(item => !item.main).map(item => item.hash));
  const forkHeights = new Set();
  for (const item of allItems) {
    if (!item.main) {
      forkHeights.add(item.height);
      if (item.prev && byHash.has(item.prev)) forkHeights.add(byHash.get(item.prev).height);
    }
  }

  const filtered = forksOnly && forkHashes.size
    ? allItems.filter(item => !item.main || forkHeights.has(item.height))
    : allItems;

  const heights = [...new Set(filtered.map(item => item.height))].sort((a, b) => a - b);
  const colIndex = new Map(heights.map((h, idx) => [h, idx]));
  const occupied = new Map();
  const laneByHash = new Map();
  const sorted = [...filtered].sort((a, b) =>
    a.height - b.height || (a.main === b.main ? a.hash.localeCompare(b.hash) : a.main ? -1 : 1)
  );

  let maxLane = 0;
  for (const item of sorted) {
    const col = colIndex.get(item.height);
    const used = occupied.get(col) || new Set();
    let lane;
    if (item.main && !used.has(0)) {
      lane = 0;
    } else {
      const parentLane = item.prev ? laneByHash.get(item.prev) : undefined;
      if (parentLane != null && parentLane > 0 && !used.has(parentLane)) {
        lane = parentLane;
      } else {
        lane = item.main ? 0 : 1;
        while (used.has(lane)) lane += 1;
      }
    }
    used.add(lane);
    occupied.set(col, used);
    laneByHash.set(item.hash, lane);
    if (lane > maxLane) maxLane = lane;
  }

  const cardW = 166;
  const cardH = 74;
  const gapX = 46;
  const gapY = 26;
  const padX = 20;
  const padY = 34;

  const nodes = sorted.map(item => {
    const col = colIndex.get(item.height);
    const lane = laneByHash.get(item.hash);
    const x = padX + col * (cardW + gapX);
    const y = padY + lane * (cardH + gapY);
    return { ...item, col, lane, x, y, width: cardW, heightPx: cardH };
  });

  const positioned = new Map(nodes.map(node => [node.hash, node]));
  const edges = [];
  for (const node of nodes) {
    if (!node.prev || !positioned.has(node.prev)) continue;
    const parent = positioned.get(node.prev);
    const x1 = parent.x + cardW;
    const y1 = parent.y + cardH / 2;
    const x2 = node.x;
    const y2 = node.y + cardH / 2;
    const mid = (x1 + x2) / 2;
    const path = y1 === y2
      ? `M ${x1} ${y1} L ${x2} ${y2}`
      : `M ${x1} ${y1} C ${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`;
    edges.push({
      id: parent.hash + "->" + node.hash,
      from: parent.hash,
      to: node.hash,
      path,
      fork: !node.main || !parent.main,
    });
  }

  const columns = heights.map((height, idx) => ({
    height,
    x: padX + idx * (cardW + gapX),
    width: cardW,
    hasFork: filtered.some(item => item.height === height && !item.main),
  }));

  const width = Math.max(460, padX * 2 + Math.max(1, heights.length) * cardW + Math.max(0, heights.length - 1) * gapX);
  const height = padY + (maxLane + 1) * cardH + maxLane * gapY + 22;

  return {
    nodes,
    edges,
    columns,
    lanes: maxLane + 1,
    width,
    height,
    stats: {
      total: allItems.length,
      canonical: allItems.filter(item => item.main).length,
      forks: forkHashes.size,
      maxHeight: allItems.length ? Math.max(...allItems.map(item => item.height)) : null,
      competingTips: [...tipsByHash.keys()].length,
    },
  };
}
