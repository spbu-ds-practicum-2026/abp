// A discovery address alone is not evidence that a peer is online.
function topology(local, reports) {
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

function drawNetwork(local, reports) {
  const {nodes, edges} = topology(local, reports);
  const stage = $("networkStage"), badge = $("networkCount");
  const count = nodes.size;
  badge.textContent = "Ноды · " + count + "　Связи · " + edges.length;
  badge.classList.toggle("live", count > 0);
  const tips = [...nodes.values()].map(n => n.tip).filter(Boolean);
  $("tipCheck").textContent = tips.length < 2
    ? "Для сверки нужны вершины хотя бы двух нод."
    : (new Set(tips).size === 1 ? "Вершины совпадают" : "Вершины различаются") +
      " · проверено " + tips.length + " из " + count;
  if (!count) {
    stage.textContent = "Нет активных нод. Запустите ноды или подключите телеметрию.";
    return 0;
  }
  const cols = count <= 3 ? 2 : Math.ceil(Math.sqrt(count * 1.6));
  const width = Math.max(560, cols * 240);
  const height = Math.max(380, Math.ceil(count / cols) * 200);
  const positions = new Map();
  const items = [...nodes.values()];
  const boxes = [...nodes].map(([key, n], i) => {
    const angle = 2 * Math.PI * i / count + (count === 4 ? Math.PI / 4 : count > 2 ? Math.PI / 2 : 0);
    const x = count > 4 ? (i % cols + 0.5) * 240 :
      width/2 + (count === 1 ? 0 : width/2 - 120) * Math.cos(angle);
    const y = count > 4 ? (Math.floor(i / cols) + 0.5) * 200 :
      height/2 + (height/2 - 90) * Math.sin(angle);
    positions.set(key, [x,y]);
    const name = n.id.length > 25 ? n.id.slice(0, 14) + "…" + n.id.slice(-8) : n.id;
    const source = n.connections ? "Локальная" : n.online ? "Телеметрия" : "Пир";
    return `<g transform="translate(${x} ${y})" class="object" data-peer="${i}" role="button" tabindex="0" aria-label="${esc(n.id)}">
      <title>${esc(n.address || n.id)}</title>
      <rect x="-105" y="-72" width="210" height="144" rx="16" stroke="#cddaf3" fill="white"/>
      <g transform="translate(0 -25) scale(.72)">${server()}</g>
      <text y="27" font-size="14" font-weight="600">${esc(name)}</text>
      <text y="51" fill="#526786" font-size="13">${source} · ${n.height == null ? "высота неизвестна" : "#" + n.height}</text>
    </g>`;
  });
  const lines = edges.map(([a,b]) => {
    const [x,y] = positions.get(a), [u,v] = positions.get(b);
    return `<line x1="${x}" y1="${y}" x2="${u}" y2="${v}" stroke="#5783ed" stroke-width="2.5"/>`;
  });
  const html = `<svg viewBox="0 0 ${width} ${height}" style="min-width:${width * .8}px; min-height:${height * .8}px" text-anchor="middle" fill="#192337" aria-label="Ноды и активные соединения">
    ${defs.replaceAll('id="', 'id="net-')}${lines.join("")}${boxes.join("").replaceAll("url(#face)", "url(#net-face)")}</svg>`;
  if (stage.dataset.layout !== html || !stage.querySelector("svg")) {
    stage.innerHTML = html;
    stage.dataset.layout = html;
  }
  stage.onclick = e => {
    const target = e.target.closest("[data-peer]");
    if (!target) return;
    const n = items[target.dataset.peer];
    dialog(n.id, json(n));
  };
  stage.onkeydown = e => { if (e.key === "Enter") stage.onclick(e); };
  return count;
}

$("managePeers").onclick = () => show("nodes");
let checkRequest = 0;
async function refreshChecks() {
  const version = ++checkRequest;
  try {
    const response = await fetch("/api/checks", {signal: AbortSignal.timeout(5000)});
    if (!response.ok) throw Error();
    const {nodes, wallet, error, tx} = await response.json();
    if (version !== checkRequest) return;
    const same = field => new Set(nodes.map(n => n[field])).size === 1;
    const checks = [
      ["P2P-сессии", nodes.every(n => n.sessions > 0)],
      ["Общий genesis", same("genesis")],
      ["Одинаковая вершина", same("tip")],
    ];
    if (wallet) checks.push(["Одинаковый баланс", same("balance")]);
    $("checks").innerHTML = nodes.length < 2 ? "Для сверки запустите обе локальные ноды." :
      checks.map(([label, ok]) => `<p>${label}<b class="${ok ? "pass" : "warn"}">${ok ? "Да" : "Нет"}</b></p>`).join("");
    $("walletInfo").innerHTML = wallet ? `<code>${esc(wallet)}</code>` +
      nodes.map(n => `<p>${esc(n.id)} · баланс ${esc(n.balance)}</p>`).join("") :
      esc(error || "Для перевода задайте DEMO_WALLET_KEY на сервере.");
    $("preview").disabled = !wallet || !nodes.length;
    $("txInfo").innerHTML = tx ? "Последний перевод<br><code>" + esc(tx) + "</code>" +
      nodes.map(n => `<p>${esc(n.id)} · ${esc(n.status)} · подтверждений ${n.confirmations}</p>`).join("") : "";
  } catch {
    if (version !== checkRequest) return;
    $("checks").textContent = "Нет данных для сверки";
    $("walletInfo").textContent = $("txInfo").textContent = "";
    $("preview").disabled = true;
  }
}
$("recheck").onclick = () => refreshNodes();
async function walletAction(path) {
  const r = await fetch("/api/checks/" + path, {
    method: "POST", headers: {"X-PM-Demo": "1"}, signal: AbortSignal.timeout(10000),
  });
  const data = await r.json();
  if (!r.ok) throw Error(data.detail || "Ошибка сервера");
  return data;
}
$("preview").onclick = async () => {
  try {
    const data = await walletAction("preview");
    dialog("Подтверждение реального перевода",
      `<p>Сумма · <b>${esc(data.amount)}</b></p><p>Отправитель</p><code>${esc(data.sender)}</code>
      <p>Получатель</p><code>${esc(data.recipient)}</code><p>Genesis</p><code>${esc(data.genesis)}</code>
      <p>TxID</p><code>${esc(data.tx)}</code><p>После отправки отменить перевод нельзя.</p>
      <button id="confirmSend">Отправить перевод</button>`);
    $("confirmSend").onclick = async e => {
      e.target.disabled = true;
      try {
        await walletAction("send/" + data.tx);
        $("detail").close();
        notify("Node 1 приняла перевод");
      } catch (error) {
        const message = "Проверьте статус по TxID. " + error.message;
        if (e.target.isConnected) e.target.replaceWith(message);
        else notify(message);
      } finally {
        refreshChecks();
      }
    };
  } catch (error) {
    notify(error.message);
  }
};
