const $ = (id) => document.getElementById(id);
const esc = (s) =>
  String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
const coords = {
  W: [84, 235],
  M1: [164, 68],
  M2: [164, 397],
  N1: [360, 119],
  N2: [360, 345],
  N3: [635, 232],
  N1A: [496, 37],
  N1B: [662, 88],
  N2A: [496, 425],
  N2B: [642, 370],
  N3A: [850, 150],
  N3B: [865, 268],
  N4: [805, 414],
  N4A: [906, 401],
  N4B: [731, 331],
  P: [58, 81],
};
const isDB = (id) => /^N\d[AB]$/.test(id);
const nameOf = (id) =>
  id === "W"
    ? "Кошельки"
    : id === "P"
      ? "Тестовый пир"
      : isDB(id)
        ? id.slice(0, 2) + " · " + id[2]
        : id?.startsWith("M")
          ? "Майнер " + id
          : id;
const defs = `<defs>
<filter id="shadow" x="-70%" y="-70%" width="240%" height="270%"><feDropShadow dx="0" dy="6" stdDeviation="5" flood-color="#213f79" flood-opacity=".18"/></filter>
<linearGradient id="face"><stop stop-color="#346af2"/><stop offset="1" stop-color="#204cd3"/></linearGradient>
<linearGradient id="disk"><stop stop-color="#0ba390"/><stop offset=".27" stop-color="#3ad3b7"/><stop offset="1" stop-color="#008b86"/></linearGradient>
<linearGradient id="gold" x2=".8" y2="1"><stop stop-color="#ffda83"/><stop offset="1" stop-color="#ef8716"/></linearGradient>
<linearGradient id="wallet" x2="1" y2="1"><stop stop-color="#af8bff"/><stop offset="1" stop-color="#7042d2"/></linearGradient>
<marker id="arrow" markerWidth="7" markerHeight="7" refX="5" refY="3" orient="auto"><path d="M0 0 6 3 0 6Z" fill="#285ffe"/></marker></defs>`;
function server() {
  return (
    [-1, 0, 1]
      .map(
        (_, i) => `<g transform="translate(0,${16 - i * 16})">
 <path d="M-42 -5 0 15 42 -5V8L0 29 -42 8Z" fill="#183eb8"/>
 <path d="M-42 -5 0 15V29L-42 8Z" fill="url(#face)"/>
 <path d="M-42 -5 0 -25 42 -5 0 16Z" fill="${i === 2 ? "#679bff" : "#91b9ff"}" stroke="#bdd4ff" stroke-linejoin="round"/>
 <path d="M-35 3 -22 9" stroke="#b3ceff" stroke-width="2.5" stroke-linecap="round"/>
 <circle cx="31" cy="7" r="2.6" fill="#59ffda"/><circle cx="23" cy="11" r="2" fill="#a0c1ff"/></g>`,
      )
      .join("") +
    '<path d="M-17 -21 0 -29 17 -21 0 -13Z M-17 -17 0 -9 17 -17" fill="none" stroke="white" stroke-width="2.6" stroke-linejoin="round"/>'
  );
}
function disk() {
  return [11, 0, -11]
    .map(
      (y) =>
        `<g transform="translate(0,${y - 4})"><path d="M-24 0V10A24 10 0 0 0 24 10V0" fill="url(#disk)"/><ellipse rx="24" ry="10" fill="#76ebd0" stroke="#cafff0"/><circle cx="14" cy="11" r="1.7" fill="white"/></g>`,
    )
    .join("");
}
const miner = `<path d="M-34 -14 -10 -28 35 -11 11 3Z" fill="#ffce6e"/><path d="M11 3 35 -11V17L11 31Z" fill="#db740c"/><path d="M-34 -14 11 3V31L-34 14Z" fill="url(#gold)"/>
<g transform="matrix(1 .38 0 1 -12 8)"><circle r="13" fill="#ab570b"/><circle r="10" fill="#814108"/>${Array.from({ length: 6 }, (_, i) => `<path d="M0 0Q-7 -3 -3 -9Q1 -9 0 0" transform="rotate(${i * 60})" fill="#ffcc70"/>`).join("")}<circle r="3" fill="#fff2c4"/></g>
<path d="M17 7 29 0M17 12 29 5M17 17 29 10" stroke="#ffdaa1" stroke-width="2"/>`;
const wallet = `<g transform="rotate(-8)"><rect x="-34" y="-25" width="63" height="48" rx="8" fill="#5932ac"/><path d="M-25 -21H22V-12H-25" fill="white"/><rect x="-34" y="-15" width="69" height="45" rx="8" fill="url(#wallet)"/><rect x="9" y="-3" width="30" height="20" rx="6" fill="#5732b5"/><circle cx="18" cy="7" r="3" fill="white"/></g>`;
let zoom = 1,
  panX = 0,
  panY = 0;
function resize(z) {
  zoom = Math.min(2.4, Math.max(0.7, z));
  if (zoom === 1) panX = panY = 0;
  $("graph").setAttribute(
    "viewBox",
    [
      (940 - 940 / zoom) / 2 + panX,
      (500 - 500 / zoom) / 2 + panY,
      940 / zoom,
      500 / zoom,
    ].join(" "),
  );
  $("scale").textContent = Math.round(100 * zoom) + "%";
}
$("plus").onclick = () => resize(zoom + 0.2);
$("minus").onclick = () => resize(zoom - 0.2);
$("scale").onclick = () => resize(1);
let drag;
$("graph").onpointerdown = (e) => {
  if (e.target.closest("[data-item]")) return;
  drag = [e.clientX, e.clientY, panX, panY];
  $("graph").setPointerCapture(e.pointerId);
};
$("graph").onpointermove = (e) => {
  if (!drag) return;
  const k = 940 / zoom / $("graph").clientWidth;
  panX = drag[2] - (e.clientX - drag[0]) * k;
  panY = drag[3] - (e.clientY - drag[1]) * k;
  resize(zoom);
};
$("graph").onlostpointercapture = () => (drag = null);
function draw(s, e) {
  const nodes = s.nodes || {},
    ids = Object.keys(nodes);
  const items = [
    "W",
    ...ids,
    ...ids.flatMap((n) => [n + "A", n + "B"]),
    ...ids.filter((n) => n === "N1" || n === "N2").map((n) => "M" + n[1]),
  ];
  if (frame.case === "i1" || frame.case === "i2") items.push("P");
  const paths = [],
    used = new Set();
  function edge(a, b, type, off = false) {
    const key = [a, b].sort().join("-");
    if (used.has(key) || !items.includes(a) || !items.includes(b)) return;
    used.add(key);
    const active = e && [e.src, e.dst].sort().join("-") === key;
    if (active && e.src === b) [a, b] = [b, a];
    const [x, y] = coords[a],
      [u, v] = coords[b],
      dist = Math.hypot(u - x, v - y);
    const dx = (u - x) / dist,
      dy = (v - y) / dist;
    const r = (id) => (isDB(id) ? 28 : id.startsWith("N") ? 49 : 36);
    const start = [x + dx * r(a), y + dy * r(a)],
      end = [u - dx * r(b), v - dy * r(b)];
    let d = "M" + start + " L" + end;
    if (key === "N1-N4") d = "M" + start + " Q750 75 " + end;
    if (key === "N4-W") d = "M" + start + " Q250 480 385 475 T" + end;
    const color = off
      ? "#e49a77"
      : active
        ? "#285ffe"
        : type === "P2P"
          ? "#8ca8ef"
          : type === "Shard"
            ? "#78cbbb"
            : "#aab9d5";
    const message =
      active && !off && !["Timeout", "Deadline", "Partition"].includes(e.op);
    const animate =
      message &&
      !frame.paused &&
      !matchMedia("(prefers-reduced-motion: reduce)").matches;
    paths.push(`<g class="link" data-item="${a}:${b}:${type}" tabindex="0" role="button" aria-label="${a} — ${b} · ${type}"><path d="${d}" stroke="transparent" stroke-width="19" fill="none"/><path d="${d}" stroke="${color}" stroke-width="${active ? 3 : 1.9}" stroke-dasharray="${off ? "4 9" : active || type === "P2P" ? "none" : "6 5"}" fill="none" ${message ? 'marker-end="url(#arrow)"' : ""}/>
   ${animate ? `<circle r="6" fill="#285ffe" stroke="white" stroke-width="2"><animateMotion dur="${Math.max(0.28, 0.87 / frame.speed)}s" repeatCount="1" fill="freeze" path="${d}"/></circle>` : ""}
   ${off ? `<text x="${(x + u) / 2}" y="${(y + v) / 2}" fill="#cd4e28" font-size="20">×</text>` : ""}</g>`);
  }
  for (const n of ids) {
    edge("W", n, "gRPC");
    edge(n, "M" + n[1], "PoW");
    for (const l of "AB") edge(n, n + l, "Shard", !nodes[n].online.includes(l));
  }
  for (const [a, b] of s.links || []) edge(a, b, "P2P");
  if (ids.length === 3 && !frame.case?.startsWith("i"))
    for (const [a, b] of [
      ["N1", "N2"],
      ["N1", "N3"],
      ["N2", "N3"],
    ])
      edge(a, b, "P2P", true);
  if (e && e.src !== e.dst) edge(e.src, e.dst, "Peer");
  const objects = items
    .map((id) => {
      const [x, y] = coords[id],
        n = nodes[id],
        db = isDB(id),
        owner = nodes[id.slice(0, 2)];
      const active = e && (e.src === id || e.dst === id),
        offline = db && !owner.online.includes(id[2]);
      const icon = n
        ? server()
        : db
          ? disk()
          : id === "W"
            ? wallet
            : id === "P"
              ? server()
              : miner;
      const label = n ? id + "   ·   #" + n.height : nameOf(id);
      const width = n ? 103 : db ? 78 : 112,
        top = n ? 50 : db ? 29 : 39;
      return `<g transform="translate(${x} ${y})" class="object" tabindex="0" role="button" aria-label="${label}" data-item="${id}">
   ${active ? `<circle class="pulse" r="${n ? 56 : 43}" stroke="${e.kind === "warn" ? "#ee9310" : "#3469ff"}" fill="#4675ff10" stroke-width="2"/>` : ""}
   <g filter="url(#shadow)" opacity="${offline ? 0.3 : 1}">${icon}</g>
   <rect x="${-width / 2}" y="${top}" width="${width}" height="26" rx="8" fill="white" stroke="${active ? "#3469ff" : "#dbe3ef"}"/>
   <text x="0" y="${top + 18}" text-anchor="middle" fill="${offline ? "#b03e19" : "#293956"}" font-size="${n ? 16 : 14}" font-weight="600">${esc(label)}</text>
   ${n && n.pool.length ? `<g transform="translate(42 -30)"><circle r="14" fill="#305bea" stroke="white" stroke-width="2"/><text fill="white" text-anchor="middle" y="5" font-size="14">${n.pool.length}</text></g>` : ""}</g>`;
    })
    .join("");
  $("graph").innerHTML = defs + paths.join("") + objects;
}

// Group copies by hash. Track the actual parent, including during reorganization.
function chain(s) {
  const all = new Map(),
    labels = new Map();
  for (const [owner, node] of Object.entries(s.nodes || {})) {
    for (const [k, t] of Object.entries(node.tx)) labels.set(t.id, k);
    for (const b of node.blocks) {
      if (!all.has(b.hash))
        all.set(b.hash, { ...b, stored: [], canonical: [], tips: [] });
      const r = all.get(b.hash);
      r.stored.push(owner + " · " + b.shard);
      if (b.main) r.canonical.push(owner);
      if (node.hash === b.hash) r.tips.push(owner);
    }
  }
  const rows = [...all.values()].sort((a, b) => a.h - b.h);
  $("chain").hidden = !rows.some((b) => b.h);
  if ($("chain").hidden) return;
  const levels = new Map(),
    pos = new Map();
  let height = 1;
  for (const b of rows) {
    const taken = levels.get(b.h) || new Set();
    let lane = pos.get(b.prev)?.lane || 0;
    while (taken.has(lane)) lane++;
    taken.add(lane);
    levels.set(b.h, taken);
    height = Math.max(height, lane + 1);
    pos.set(b.hash, { lane, x: 8 + 94 * b.h, y: 6 + lane * 54 });
  }
  const segments = [],
    boxes = [];
  for (const b of rows) {
    const { x, y } = pos.get(b.hash),
      p = pos.get(b.prev);
    const color = !b.canonical.length
      ? "#d88329"
      : b.tips.length
        ? "#275ae4"
        : "#607599";
    if (p)
      segments.push(
        `<path d="M${p.x + 72} ${p.y + 20} L${x} ${y + 20}" stroke="${color}" stroke-width="2"/>`,
      );
    const line =
      b.tx
        .map((k) => labels.get(k))
        .filter(Boolean)
        .join(", ") || b.hash.slice(0, 7);
    boxes.push(
      `<g transform="translate(${x},${y})" role="button" tabindex="0" class="block" data-hash="${b.hash}"><rect width="72" height="41" rx="8" fill="${!b.canonical.length ? "#fff5e5" : b.tips.length ? "#e6eeff" : "white"}" stroke="${color}"/><text x="36" y="16" text-anchor="middle" font-weight="600" fill="${color}">#${b.h} ${line.length < 5 ? line : ""}</text><text x="36" y="32" text-anchor="middle" fill="${color}" font-size="${b.tips.length > 3 ? 9 : 11}">${b.tips.join("·") || b.hash.slice(0, 7)}</text></g>`,
    );
  }
  const track = $("chain"),
    prev = track.scrollLeft,
    follow = prev + track.clientWidth >= track.scrollWidth - 8;
  track.innerHTML = `<svg width="${94 * (rows.at(-1).h + 1)}" height="${height * 54}">${segments.join("") + boxes.join("")}</svg>`;
  track.scrollLeft = follow ? track.scrollWidth : prev;
  track.onclick = (e) => {
    const b = all.get(e.target.closest("[data-hash]")?.dataset.hash);
    if (b)
      dialog(
        "Блок #" + b.h,
        "<p>Основная цепь · " +
          (b.canonical.join(", ") || "ни на одном узле") +
          "</p><p>Записи · " +
          b.stored.join(", ") +
          "</p>" +
          json(b),
      );
  };
  track.onkeydown = (e) => {
    if (e.key === "Enter") track.onclick(e);
  };
}
