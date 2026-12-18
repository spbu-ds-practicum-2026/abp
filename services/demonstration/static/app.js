const catalog = {
  1: [
    "Первый перевод и повтор",
    "A отправляет B 100 монет. Ответ N1 теряется. Проверим, почему повторный запрос не приводит к двойному списанию.",
  ],
  2: [
    "Доставка и отказ узла",
    "Изолируем N3, доставим T2 майнеру и переключим клиента на N1 после таймаута в 2 секунды.",
  ],
  "2b": [
    "Потеря первой доставки",
    "Пропустим первый обмен T2 и повторим опрос на том же TCP-соединении через 30 секунд. Протокол использует pull.",
  ],
  3: [
    "Форк и реорганизация",
    "T4 и X тратят один выход. Сравним ветви из четырёх и трёх блоков и проверим откат наград.",
  ],
  4: [
    "Подключение N4",
    "После T5 новый узел получит цепочку от N1. Сверим все пять переводов, вершины, UTXO и эмиссию.",
  ],
  all: [
    "Все четыре сценария",
    "Один genesis и одна сеть от первого перевода до подключения N4. Отдельный вариант 2б запускается самостоятельно.",
  ],
  i1: [
    "Валидация данных",
    "Проверим пять неверных переводов, десять вариантов блока и приём контрольного блока на трёх узлах.",
  ],
  i2: [
    "Равные ветви",
    "X1 остаётся вершиной при получении Y1. После Y2 перевод возвращается в мемпул и попадает в новый блок.",
  ],
  i3: [
    "Сбой до фиксации",
    "Остановим узел после записи тела на шард, перезапустим и проверим повтор и чтение через границы сегментов.",
  ],
  i4: [
    "Недостающий родитель",
    "Проверим несовместимый genesis. Передадим X2 до X1 и запустим запрос недостающих блоков со стенда.",
  ],
  i5: [
    "Недоступный шард",
    "Остановим шард A узла N1 и сравним его с N2. Затем восстановим шард и повторим запись блока #4.",
  ],
};
let frame = { state: {}, speed: 1 },
  historyLog = [],
  selected = "1",
  group = "e",
  view = "map",
  inspect = null,
  remoteHeight;
const busy = () => frame.status === "running";
const json = (value) =>
  "<pre>" + esc(JSON.stringify(value, null, 2)) + "</pre>";
const table = (heads, rows) =>
  "<table><thead><tr>" +
  heads.map((x) => "<th>" + x + "</th>").join("") +
  "</tr></thead><tbody>" +
  rows
    .map((r) => "<tr>" + r.map((c) => "<td>" + c + "</td>").join("") + "</tr>")
    .join("") +
  "</tbody></table>";
function notify(msg) {
  $("toast").textContent = msg;
  $("toast").hidden = false;
  clearTimeout(notify.timer);
  notify.timer = setTimeout(() => ($("toast").hidden = true), 3500);
}
async function control(action) {
  try {
    const r = await fetch("/api/control/" + action, {
      method: "POST",
      headers: { "X-PM-Demo": "1" },
    });
    if (!r.ok) notify((await r.json()).detail);
  } catch {
    notify("Нет соединения со стендом");
  }
}
function cases() {
  const keys =
    group === "e"
      ? ["1", "2", "2b", "3", "4", "all"]
      : ["i1", "i2", "i3", "i4", "i5"];
  $("count").textContent = String(keys.length).padStart(2, "0");
  $("cases").innerHTML = keys
    .map(
      (k) =>
        `<button class="case ${selected === k ? "selected" : ""}" data-key="${k}" ${busy() ? "disabled" : ""}><span>${k === "all" ? "▶▶" : k === "2b" ? "2б" : "0" + k.at(-1)}</span>${catalog[k][0]}</button>`,
    )
    .join("");
  $("description").textContent =
    catalog[selected][1] +
    (["2", "2b", "3", "4"].includes(selected)
      ? " Предыдущие этапы выполняются ускоренно."
      : "");
  document.querySelectorAll("[data-group]").forEach((b) => {
    b.classList.toggle("active", b.dataset.group === group);
    b.disabled = busy();
  });
}
$("cases").onclick = (e) => {
  const b = e.target.closest("[data-key]");
  if (b && !busy()) {
    selected = b.dataset.key;
    cases();
  }
};
document.querySelectorAll("[data-group]").forEach(
  (b) =>
    (b.onclick = () => {
      group = b.dataset.group;
      selected = group === "e" ? "1" : "i1";
      cases();
    }),
);
function show(v) {
  view = v;
  $("nodes").hidden = v !== "nodes";
  $("map").hidden = v !== "map";
  $("audit").hidden = v !== "audit";
  document
    .querySelectorAll("[data-view]")
    .forEach((b) => b.classList.toggle("active", b.dataset.view === v));
  if (v === "audit") audit();
}
document
  .querySelectorAll("[data-view]")
  .forEach((b) => (b.onclick = () => show(b.dataset.view)));
$("play").onclick = () =>
  control(busy() ? (frame.paused ? "resume" : "pause") : selected);
for (const id of ["reset", "step", "stop"]) $(id).onclick = () => control(id);
$("speed").onchange = (e) => control(e.target.value);
$("expand").onclick = () => document.body.classList.toggle("focus");
document.addEventListener("keydown", (e) => {
  if (view !== "map" || $("detail").open || e.target.matches("input,select")) return;
  if (e.key === "Escape") document.body.classList.remove("focus");
  if (
    e.code === "Space" &&
    busy() &&
    (!e.target.matches("button") || document.body.classList.contains("focus"))
  ) {
    e.preventDefault();
    $("play").click();
  }
  if (e.key === "ArrowRight" && busy() && frame.paused) control("step");
});
function render() {
  const last = historyLog.at(-1),
    s = frame.state;
  if (catalog[frame.case] && (busy() || frame.reset)) {
    selected = frame.case;
    group = selected.startsWith("i") ? "i" : "e";
  }
  cases();
  $("speed").value = frame.speed + "x";
  $("play").textContent = busy()
    ? frame.paused
      ? "▶　Продолжить"
      : "Ⅱ　Пауза"
    : "▶　Запустить сценарий";
  $("reset").disabled = busy();
  $("actions").style.display = busy() ? "flex" : "none";
  $("step").disabled = !frame.paused;
  $("connection").textContent =
    frame.paused && busy()
      ? "Пауза"
      : s.nodes
        ? Object.keys(s.nodes).length +
          (Object.keys(s.nodes).length === 1 ? " узел" : " узла") +
          " · стенд"
        : "Подготовка";
  $("connection").className = "badge live";
  draw(s, busy() ? last : null);
  if (frame.paused || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    $("graph").pauseAnimations();
  } else {
    $("graph").unpauseAnimations();
  }
  chain(s);
  const result = {
    ready: "Сеть готова",
    passed: "✓ Проверки пройдены",
    failed: "Ошибка",
    stopped: "Остановлено",
    running: last?.op || "Подготовка",
  };
  $("caption").className = frame.status;
  $("caption").innerHTML =
    "<b>" +
    esc(result[frame.status]) +
    "</b>" +
    esc(
      last
        ? (last.src && last.dst !== last.src
            ? last.src + " → " + last.dst + " · "
            : "") + last.text
        : busy()
          ? "Запускаем узлы и шарды…"
          : "Выберите сценарий или нажмите на узел, чтобы изучить его состояние.",
    );
  $("total").textContent =
    historyLog.length || Object.keys(s.nodes || {}).length;
  if (last) {
    const atTop = $("log").scrollTop < 5;
    if (frame.reset || $("log").querySelector("[data-node]"))
      $("log").replaceChildren();
    $("log").insertAdjacentHTML(
      "afterbegin",
      frame.events
        .map(
          (e, i) =>
            `<button class="row event ${e.kind}" data-event="${historyLog.length - frame.events.length + i}"><time>${new Date(e.time * 1000).toLocaleTimeString("ru")}</time><strong>${esc(e.src === e.dst ? e.src : e.src + " → " + e.dst)}</strong><b>${esc(e.op)}</b><span>${esc(e.text)}</span></button>`,
        )
        .reverse()
        .join(""),
    );
    if (atTop) $("log").scrollTop = 0;
  } else {
    $("log").innerHTML = Object.entries(s.nodes || {})
      .map(
        ([k, n]) =>
          `<button class="row event ok" data-node="${k}"><strong>${k} · #${n.height}</strong><b>Genesis</b><span>Вершина зафиксирована · ${n.hash.slice(0, 18)}… · UTXO ${n.total}</span></button>`,
      )
      .join("");
  }
  if (view === "audit") audit();
  if (inspect && $("detail").open) details(inspect);
}
const stream = new EventSource("/api/events");
stream.onmessage = (m) => {
  frame = JSON.parse(m.data);
  if (frame.reset) historyLog = [];
  historyLog.push(...frame.events);
  render();
};
stream.onerror = () => {
  $("connection").textContent = "Переподключение…";
  $("connection").className = "badge";
};
function dialog(title, html) {
  $("title").textContent = title;
  $("body").innerHTML = html;
  if (!$("detail").open) $("detail").showModal();
}
$("close").onclick = () => $("detail").close();
$("detail").onclose = () => (inspect = null);
$("detail").onclick = (e) => {
  if (
    e.target === $("detail") &&
    e.clientX < $("detail").getBoundingClientRect().left
  )
    $("detail").close();
};
function details(key) {
  inspect = key;
  const s = frame.state,
    [a, b, type] = key.split(":"),
    n = s.nodes?.[a.slice(0, 2)];
  const messages = historyLog.filter((e) =>
    b
      ? (e.src === a && e.dst === b) || (e.src === b && e.dst === a)
      : e.src === a || e.dst === a,
  );
  if (b) {
    const desc = {
      P2P: "TCP · hello сверяет genesis и версию. Пир запрашивает hashes, block, inventory и transaction.",
      Shard:
        "gRPC · PutBlock сохраняет тело по высоте и хешу. GetBlock возвращает его из SQLite.",
      PoW: "Core Miner · сборка coinbase и транзакций, поиск nonce, проверка кандидата через NodeStore.",
      gRPC: "NodeService · подготовка перевода, отправка, запрос баланса и статуса.",
      Peer: "Тестовый ввод блока через обработчик NodeStore.",
    };
    dialog(
      a + " ↔ " + b + " · " + type,
      "<p>" +
        desc[type] +
        "</p>" +
        (type === "P2P"
          ? "Сессия TCP · " +
            (s.links?.some((pair) => pair.includes(a) && pair.includes(b))
              ? "открыта"
              : "закрыта")
          : "") +
        "<h3>События на связи · " +
        messages.length +
        "</h3>" +
        json(messages.slice().reverse()),
    );
  } else if (a === "W") {
    dialog(
      "Кошельки · Ed25519",
      "<p>Балансы по данным N1. Адрес — SHA-256 открытого ключа.</p>" +
        json(s.nodes?.N1?.balances) +
        json(s.addresses) +
        json(s.transfers),
    );
  } else if (a.startsWith("M")) {
    dialog(
      nameOf(a),
      "<p>PoW · 8 нулевых битов. Награда — 50 монет за принятый блок.</p>" +
        json({
          address: s.addresses?.[a],
          balance: s.nodes?.["N" + a[1]]?.balances[a],
          last: messages.at(-1),
        }),
    );
  } else if (a === "P")
    dialog(
      "Тестовый пир",
      "Подаёт блоки непосредственно в обработчик приёма узла." +
        json(messages.at(-1)),
    );
  else if (n && isDB(a)) {
    dialog(
      "Node DB · " + nameOf(a),
      "<p>Шард " +
        a[2] +
        " · " +
        (n.online.includes(a[2]) ? "доступен" : "отключён") +
        " · SQLite / gRPC</p>" +
        json(n.blocks.filter((r) => r.shard === a[2])),
    );
  } else if (n) {
    dialog(
      "Узел " + a + " · #" + n.height,
      "<p>Хеш вершины</p><code>" +
        n.hash +
        "</code><h3>Балансы</h3>" +
        json(n.balances) +
        "<h3>Мемпул · " +
        n.pool.length +
        "</h3>" +
        json(n.pool) +
        "<h3>Статусы и подтверждения</h3>" +
        json(n.tx) +
        "<h3>UTXO</h3>" +
        json(n.outputs) +
        "<h3>Индекс транзакций</h3>" +
        json(n.index),
    );
  } else dialog("Состояние", "Компонент отсутствует в этой конфигурации.");
}
$("graph").onclick = (e) => {
  const g = e.target.closest("[data-item]");
  if (g) details(g.dataset.item);
};
$("graph").onkeydown = (e) => {
  if (e.key === "Enter") $("graph").onclick(e);
};
$("log").onclick = (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.node) return details(b.dataset.node);
  const item = historyLog[b.dataset.event];
  dialog(item.op, "<p>" + esc(item.text) + "</p>" + json(item));
};
$("hint").onclick = () =>
  dialog(
    "Как читать граф",
    "<p>Синие серверы — узлы. Под каждым показана высота, синий счётчик показывает размер мемпула. Сплошные линии соединяют пиры, пунктирные — сервисы. Крестик означает разрыв.</p><p>Движущаяся точка показывает направление события. Нажмите на компонент, связь или запись журнала для просмотра данных. Масштабируется кнопками + и −, холст можно перетаскивать.</p><p>Пробел — пауза между событиями, → — один шаг на паузе, Esc — выход из режима графа.</p><p>Каждый запуск создаёт новую локальную сеть. Внешняя нода доступна отдельно только для чтения.</p>",
  );
$("download").onclick = () => {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(
    new Blob([JSON.stringify({ ...frame, events: historyLog }, null, 2)], {
      type: "application/json",
    }),
  );
  a.download = "pm-wallet-" + (frame.case || "genesis") + ".json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};
function audit() {
  const nodes = frame.state.nodes || {},
    names = Object.keys(nodes);
  if (!names.length) {
    $("summary").textContent = "Подготовка сети…";
    $("storage").innerHTML = $("transactions").innerHTML = "";
    return;
  }
  const owner = nodes[$("owner").value] ? $("owner").value : names[0];
  $("owner").innerHTML = names
    .map((n) => "<option>" + n + "</option>")
    .join("");
  $("owner").value = owner;
  const n = nodes[owner];
  $("summary").innerHTML =
    table(
      ["Узел", "Высота", "Хеш вершины", "A", "B", "C", "M1", "M2"],
      names.map((k) => [
        k,
        nodes[k].height,
        "<code>" + nodes[k].hash + "</code>",
        ...Object.values(nodes[k].balances),
      ]),
    ) +
    `<p><b>${new Set(names.map((k) => nodes[k].hash)).size === 1 ? "Вершины совпадают" : "Вершины различаются"}</b>　·　${owner}　 Genesis ${n.genesis} + coinbase ${n.rewards} = ${n.genesis + n.rewards}　·　UTXO ${n.total} ${n.total === n.genesis + n.rewards ? "✓" : "≠"}</p>`;
  const q = $("search").value.trim().toLowerCase();
  const rows = Object.entries(n.tx).filter(
    ([k, t]) => !q || k.toLowerCase() === q || t.id.includes(q),
  );
  const results = rows.map(([k, t]) => [
    k,
    "<code>" + t.id + "</code>",
    t.status,
    t.count,
    t.hits.length,
    t.hits
      .map(
        (h) =>
          "#" +
          h +
          " <code>" +
          n.blocks.find((r) => r.h === h && r.main).hash +
          "</code>",
      )
      .join("<br>") || "—",
  ]);
  if (!rows.length && /^[a-f0-9]{64}$/.test(q)) {
    const hits = n.blocks.filter((r) => r.main && r.tx.includes(q));
    results.push([
      "—",
      "<code>" + q + "</code>",
      "—",
      "—",
      hits.length,
      hits
        .map((r) => "#" + r.h + " <code>" + r.hash + "</code>")
        .join("<br>") || "—",
    ]);
  }
  $("transactions").innerHTML = results.length
    ? table(
        ["Имя", "txId", "Статус", "Подтв.", "Вхождений", "Блоки основной цепи"],
        results,
      )
    : "<p>Нет подходящих переводов</p>";
  $("storage").innerHTML =
    "<h3>Node DB · " +
    owner +
    " · записи шардов</h3>" +
    table(
      ["Владелец", "Машина", "Сегмент", "Высота", "Хеш блока", "Цепь"],
      n.blocks.map((r) => [
        owner,
        r.shard,
        r.segment,
        r.h,
        "<code>" + r.hash + "</code>",
        r.main ? "Основная" : "Вне основной",
      ]),
    ) +
    "<h3>UTXO · " +
    owner +
    "</h3>" +
    json(n.outputs);
}
$("owner").onchange = audit;
$("search").oninput = audit;
async function query(key, tx = false) {
  const r = await fetch(
    "/api/remote?tx=" + tx + (key ? "&key=" + encodeURIComponent(key) : ""),
  );
  const data = await r.json();
  if (!r.ok) throw Error(data.detail);
  return data;
}
async function remote() {
  try {
    remoteHeight = (await query()).height;
    $("remoteLabel").textContent = "Внешняя нода · #" + remoteHeight;
    $("remote").firstElementChild.classList.add("online");
  } catch {
    remoteHeight = null;
    $("remoteLabel").textContent = "Внешняя нода · нет связи";
    $("remote").firstElementChild.classList.remove("online");
  }
}
$("remote").onclick = () => {
  dialog(
    "Внешняя нода · gRPC / TLS",
    "<code>node.pmwallet.m-xim.ru:443</code><p>Высота по GetBalance · " +
      (remoteHeight ?? "нет ответа") +
      '. Отдельная сеть, только чтение.</p><select id="mode"><option>Баланс адреса</option><option>Статус txId</option></select><input id="key" placeholder="64 шестнадцатеричных символа"><button id="lookup">Запросить</button><pre id="answer"></pre>',
  );
  $("lookup").onclick = async () => {
    const out = $("answer"),
      key = $("key").value.trim();
    if (!key) {
      out.textContent = "Укажите адрес или txId";
      return;
    }
    out.textContent = "Запрос…";
    try {
      out.textContent = JSON.stringify(
        await query(key, $("mode").selectedIndex === 1),
        null,
        2,
      );
    } catch (e) {
      out.textContent = e.message;
    }
  };
};
cases();
remote();
setInterval(remote, 15000);

function nodeCard(node) {
  return `<article class="node-card">
    <div class="heading">
      <h2>${esc(node.id)}</h2>
      <span class="badge ${node.online ? "live" : ""}">${node.online ? "В сети" : "Нет связи"}</span>
    </div>
    <p>${esc(node.address || "P2P выключен")} · отчёт ${node.age} с назад</p>
    <div class="node-stats">
      <div>Высота<strong>#${node.height}</strong></div>
      <div>Мемпул<strong>${node.mempool}</strong></div>
      <div>Известные пиры<strong>${node.peers.length}</strong></div>
    </div>
    <dl>
      <dt>Вершина цепочки</dt><dd>${esc(node.tip)}</dd>
      <dt>Genesis</dt><dd>${esc(node.genesis)}</dd>
      <dt>Адреса известных пиров</dt><dd>${node.peers.map(esc).join(", ") || "—"}</dd>
    </dl>
  </article>`;
}

async function refreshNodes() {
  const status = $("liveStatus");
  try {
    const response = await fetch("/api/nodes", { signal: AbortSignal.timeout(5000) });
    if (!response.ok) throw new Error();
    const nodes = await response.json();
    const online = nodes.filter((node) => node.online);
    $("nodesTab").textContent = "Ноды P2P · " + online.length;
    status.textContent = `В сети ${online.length} из ${nodes.length}`;
    status.classList.toggle("live", online.length > 0);
    $("liveHint").textContent = nodes.length
      ? "После 15 секунд без отчёта нода отмечается как недоступная. Известные пиры могут быть отключены."
      : "Нет отчётов. Запустите ноду с TELEMETRY_URL=" + location.origin;
    $("nodeList").innerHTML = nodes.map(nodeCard).join("");
  } catch {
    $("nodesTab").textContent = "Ноды P2P";
    status.classList.remove("live");
    status.textContent = "Нет связи с сервером";
    $("liveHint").textContent = "Повторяем подключение…";
    $("nodeList").replaceChildren();
  } finally {
    setTimeout(refreshNodes, 2000);
  }
}
if (location.hash === "#nodes") show("nodes");
refreshNodes();
