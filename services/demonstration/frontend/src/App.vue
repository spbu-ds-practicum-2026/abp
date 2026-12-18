<script setup>
import {
  DialogClose, DialogContent, DialogOverlay, DialogPortal, DialogRoot, DialogTitle,
  ToggleGroupItem, ToggleGroupRoot,
} from "reka-ui";
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import ActivityJournal from "./ActivityJournal.vue";
import ChainAudit from "./ChainAudit.vue";
import ChainTree from "./ChainTree.vue";
import LiveScenarioPanel from "./LiveScenarioPanel.vue";
import NetworkGraph from "./NetworkGraph.vue";
import ShardPanel from "./ShardPanel.vue";
import { describeActivity } from "./activity.js";
import { liveGraph, scenarioGraph } from "./network.js";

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
  nodes: [
    "Добавление и отключение нод",
    "Отключим N3, продолжим добычу, подключим новый N4 и вернём N3. Сверим цепочку и данные всех четырёх нод.",
  ],
  all: [
    "Сквозной прогон 1–4",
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

const operations = {
  hello: "Пир представился", inventory: "Обмен мемпулами", transaction: "Транзакция",
  block: "Передача блока", hashes: "Сверка цепочки", peers: "Обмен адресами",
  PrepareTransaction: "Подготовка перевода", SubmitTransaction: "Отправка перевода",
  GetBlockTemplate: "Шаблон для майнера", SubmitBlock: "Приём блока",
  PutBlock: "Запись на шард", GetBlock: "Чтение с шарда",
  PENDING: "В мемпуле", CONFIRMED: "Подтверждена", FINALIZED: "Финализирована",
  REJECTED: "Отклонена", NOT_FOUND: "Не найдена",
};

const stateLabels = {
  ready: "Готов к запуску", running: "Выполняется", passed: "Проверки пройдены",
  failed: "Ошибка сценария", stopped: "Остановлен", inconclusive: "Недостаточно наблюдений",
};
const speedOptions = [
  { value: "0.25x", label: "0.25x (медл.)" },
  { value: "0.5x", label: "0.5x" },
  { value: "1x", label: "1x" },
  { value: "2x", label: "2x" },
  { value: "4x", label: "4x" },
  { value: "8x", label: "8x" },
];

const roleIcons = { wallet: "wallet", node: "server", client: "wallet", miner: "zap", shard: "database" };
const formatTime = new Intl.DateTimeFormat("ru", { timeStyle: "medium" });
const pretty = data => JSON.stringify(data, null, 2);
const short = (value, limit = 22) => value?.length > limit
  ? value.slice(0, limit - 9) + "…" + value.slice(-8) : value;

async function request(path, method = "GET", payload) {
  const response = await fetch(path, {
    method,
    headers: method === "POST"
      ? { "X-PM-Demo": "1", ...(payload ? { "Content-Type": "application/json" } : {}) }
      : {},
    body: payload ? JSON.stringify(payload) : undefined,
    signal: AbortSignal.timeout(6000),
    cache: "no-store",
  });
  const result = await response.json();
  if (!response.ok) {
    throw new Error(typeof result.detail === "string" ? result.detail : "Ошибка запроса · " + response.status);
  }
  return result;
}

const routeMode = () => ({ "#scenarios": "scenarios", "#automatic": "automatic" })[location.hash] || "live";
const mode = ref(routeMode());
const isLab = computed(() => mode.value === "scenarios");
const automatic = computed(() => mode.value === "automatic");
const isPlan = computed(() => isLab.value || automatic.value);
const primaryMode = computed(() => isLab.value ? "scenarios" : "automatic");
const live = ref({ nodes: [], local_nodes: [], seeds: [], running: false });
const shardDetails = ref({});
const loadingShardIndex = ref(null);
const localNodesList = computed(() => {
  if (live.value.local_nodes?.length) return live.value.local_nodes;
  const byIndex = new Map((live.value.nodes || []).map(node => [node.index, node]));
  return [1, 2].map(index => {
    const running = byIndex.get(index);
    return {
      index,
      id: `Node ${index}`,
      running: Boolean(running),
      address: running?.address || null,
      height: running?.height ?? null,
      sessions: running?.connections?.length ?? 0,
    };
  });
});
const allLocalRunning = computed(() => localNodesList.value.length > 0 && localNodesList.value.every(n => n.running));
const walletReady = computed(() =>
  (live.value.nodes || []).some(node => node.connections?.some(peer => peer.synced && peer.tip === node.tip))
);
const liveScenario = shallowRef({ status: "ready", results: [], catalog: [] });
const reports = ref([]);
const checks = ref({ nodes: [] });
const guidedFrame = shallowRef({ state: {}, speed: 1, status: "ready", stepIndex: -1, totalSteps: 0, atLatest: true });
const autoFrame = shallowRef({ state: {}, speed: 4, status: "ready", stepIndex: -1, totalSteps: 0, atLatest: true });
const liveLog = shallowRef([]);
const guidedLog = shallowRef([]), autoLog = shallowRef([]);
const liveConnection = ref("connecting"), labConnection = ref("connecting"), autoConnection = ref("connecting");
const liveLoaded = ref(false), lastCheck = ref(null);
const pending = ref("");
const notice = ref("");
const guidedSelection = ref("1"), autoSelection = ref("all");
const selected = computed({
  get: () => (automatic.value ? autoSelection : guidedSelection).value,
  set: value => { (automatic.value ? autoSelection : guidedSelection).value = value; },
});
const frame = computed(() => (automatic.value ? autoFrame : guidedFrame).value);
const labLog = computed(() => (automatic.value ? autoLog : guidedLog).value);
const graph = ref(null);
const detail = ref(null), dialogTarget = shallowRef("body");
let dialogTrigger;
const lookupMode = ref("balance"), lookupKey = ref(""), lookupAnswer = ref(null);
const logFilter = ref("chain");
let liveStream, labStream, autoStream, refreshTimer, notifyTimer, refreshInFlight, liveRefreshTimer;
let sequence = 0;

const stepIndex = computed(() => frame.value.stepIndex ?? (labLog.value.length - 1));
const totalSteps = computed(() => frame.value.totalSteps ?? labLog.value.length);
const atLatest = computed(() => frame.value.atLatest ?? true);
const activeStepEntry = computed(() => (isPlan.value && stepIndex.value >= 0 ? labLog.value[stepIndex.value] || null : null));
const inspectedEvent = computed(() => {
  if (!isLab.value || !activeStepEntry.value?.visual) return null;
  if (frame.value.paused || !atLatest.value || !busy.value) return activeStepEntry.value;
  return null;
});
const activeLog = computed(() => isPlan.value ? labLog.value : liveLog.value);
const scopedLabLog = computed(() => (isLab.value && stepIndex.value >= 0 ? labLog.value.slice(0, stepIndex.value + 1) : labLog.value));
const recentEvents = computed(() => (isPlan.value ? scopedLabLog.value : liveLog.value).slice(-16));
const latestActivity = computed(() => (isPlan.value ? scopedLabLog.value : liveLog.value).findLast(event => event.visual));
const clientContact = computed(() => {
  const event = scopedLabLog.value.findLast(entry => entry.src === "W" || entry.dst === "W");
  return event?.src === "W" ? event.dst : event?.src;
});
const visibleLog = computed(() => activeLog.value.filter(event => logFilter.value === "all" ||
  (logFilter.value === "chain" && event.visual) ||
  (logFilter.value === "warnings" ? ["warn", "error"].includes(event.tone) : event.type === logFilter.value))
  .slice().reverse());
const model = computed(() => isPlan.value
  ? scenarioGraph(frame.value.state, activeStepEntry.value || labLog.value.at(-1), clientContact.value)
  : liveGraph(live.value, reports.value, checks.value.wallet));
const graphNodes = computed(() => model.value.items.filter(item => item.type === "node"));
const graphMiners = computed(() => model.value.items.filter(item => item.type === "miner"));
const activeMinerCount = computed(() => graphMiners.value.filter(item => !item.idle).length);
const graphShards = computed(() => model.value.items.filter(item => item.type === "shard"));
const onlineShardCount = computed(() => graphShards.value.filter(item => !item.offline).length);
const p2pCount = computed(() => model.value.links.filter(link => link.type === "p2p").length);
const heights = computed(() => graphNodes.value.map(item => item.data.height).filter(Number.isFinite));
const tipHeight = computed(() => heights.value.length ? "#" + Math.max(...heights.value) : "—");
const connection = computed(() => automatic.value ? autoConnection.value : isLab.value ? labConnection.value : liveConnection.value);
const busy = computed(() => frame.value.status === "running");
const canStepBack = computed(() => isLab.value && stepIndex.value > 0);
const canStepForward = computed(() => isLab.value && ((totalSteps.value > 0 && stepIndex.value < totalSteps.value - 1) || (busy.value && frame.value.paused)));
const scenarioStatus = computed(() => selected.value === frame.value.case ? frame.value.status : "ready");
const scenarioLabel = computed(() => {
  if (isLab.value && !atLatest.value && totalSteps.value > 0) return `Просмотр шага ${stepIndex.value + 1} / ${totalSteps.value}`;
  return frame.value.paused && busy.value ? "На паузе" : stateLabels[scenarioStatus.value];
});
const graphRun = computed(() => {
  const event = latestActivity.value;
  const actors = event ? [event.src, event.dst].filter(Boolean) : [];
  if (isPlan.value) {
    const data = frame.value;
    if (!catalog[data.case]) return null;
    const logSlice = scopedLabLog.value;
    const chapter = logSlice.findLast(entry => entry.op.startsWith("E2E · "));
    const current = chapter ? Number(chapter.op.split("·")[1]) : 0;
    const count = data.case === "all" ? 4 : Number(data.case[0]);
    const steps = count > 1 ? ["Перевод", "Доставка", "Реорганизация", "Новый узел"]
      .slice(0, count).map((label, index) => {
        const id = index + 1;
        const status = (data.status === "passed" && atLatest.value) || id < current ? "done"
          : id === current && data.status === "failed" && atLatest.value ? "failed"
          : id === current && (busy.value || !atLatest.value) ? "active" : "waiting";
        return { id, label, status };
      }) : [];
    const currentEntry = activeStepEntry.value;
    return {
      title: catalog[data.case][0], status: data.status, steps,
      actors: busy.value || !atLatest.value ? actors : [],
      statusLabel: isLab.value && !atLatest.value && totalSteps.value > 0
        ? `Шаг ${stepIndex.value + 1} / ${totalSteps.value}`
        : data.paused && busy.value ? "На паузе" : stateLabels[data.status],
      message: !atLatest.value && currentEntry ? currentEntry.text
        : data.status === "failed" ? labLog.value.at(-1)?.text
        : data.status === "passed" ? (currentEntry?.text || "Проверки тест-плана завершены")
        : busy.value ? currentEntry?.text || event?.text || chapter?.text || "Подготовка цепочки" : "",
    };
  }
  const data = liveScenario.value;
  if (!data.case) return null;
  const availability = data.catalog.find(item => item.id === data.case);
  const active = data.catalog.find(item => item.id === data.active_case);
  const last = data.results.at(-1);
  return {
    title: availability?.title || "Проверка живой сети", status: data.status,
    statusLabel: stateLabels[data.status],
    actors: data.status === "running" ? data.actors?.length ? data.actors : actors : [],
    steps: (data.steps || []).map(step => ({ ...step, status: step.status === "active" && data.status !== "running"
      ? data.status === "failed" ? "failed" : "waiting" : step.status })),
    message: data.message || (data.status === "running" ? active?.description : last?.message),
  };
});
const localChecks = computed(() => {
  const nodes = checks.value.nodes;
  if (nodes.length < 2) return [];
  const same = field => nodes.every(node => node[field] === nodes[0][field]);
  const rows = [
    ["Активные P2P-сессии", nodes.every(node => node.sessions > 0)],
    ["Общий genesis", same("genesis")],
    ["Одинаковая вершина", same("tip")],
  ];
  if (checks.value.wallet) rows.push(["Одинаковый баланс", same("balance")]);
  return rows;
});
const labNodes = computed(() => Object.keys(frame.value.state.nodes || {}));
const chainSources = computed(() => {
  if (isPlan.value) {
    return Object.entries(frame.value.state.nodes || {}).map(([id, node]) => ({
      id,
      name: id,
      tip: node.hash,
      height: node.height,
      localIndex: null,
      blocks: node.blocks || [],
    }));
  }
  const sources = [];
  const localIds = new Set();
  const aliases = new Map();
  for (const node of live.value.nodes || []) {
    localIds.add(node.address);
    if (node.identity) aliases.set(node.identity, node.address);
    sources.push({
      id: node.address,
      name: node.id,
      tip: node.tip,
      height: node.height,
      localIndex: node.index,
      blocks: node.blocks || [],
    });
  }
  for (const report of reports.value || []) {
    if (!report.online) continue;
    const id = aliases.get(report.id) || (report.address && aliases.get(report.address)) || report.address || `id:${report.id}`;
    if (localIds.has(id)) continue;
    sources.push({
      id,
      name: report.name || report.id,
      tip: report.tip,
      height: report.height,
      localIndex: null,
      blocks: report.blocks || [],
    });
  }
  return sources;
});
const labEvidence = computed(() => {
  const nodes = Object.values(frame.value.state.nodes || {});
  if (!nodes.length) return null;
  const same = field => nodes.every(node => JSON.stringify(node[field]) === JSON.stringify(nodes[0][field]));
  const transactions = Object.entries(nodes[0].tx || {});
  return {
    tips: same("hash"),
    outputs: same("outputs") && same("index"),
    emission: nodes.every(node => node.total === node.genesis + node.rewards),
    transactions: transactions.map(([name, tx]) => ({ name, status: tx.status, count: tx.count, hits: tx.hits.length })),
  };
});

function notify(message) {
  notice.value = message;
  clearTimeout(notifyTimer);
  notifyTimer = setTimeout(() => { notice.value = ""; }, 6000);
}
function showDetail(type, title, payload) {
  if (!detail.value) {
    dialogTrigger = document.activeElement;
    dialogTarget.value = document.fullscreenElement || "body";
  }
  detail.value = { type, title, payload };
}
function closeDetail(open) {
  if (!open) detail.value = null;
}
function restoreDialogFocus(event) {
  if (dialogTrigger instanceof HTMLElement && dialogTrigger.isConnected) {
    event.preventDefault();
    dialogTrigger.focus();
  }
}
function inspect(item) {
  showDetail("component", item.name, item);
}
function inspectAudit() {
  showDetail("audit", "Сверка цепочки по тест-плану");
}
function modeChanged() {
  mode.value = routeMode();
}
function selectMode(next) {
  if (!next || mode.value === next) return;
  location.hash = next === "live" ? "network" : next;
  mode.value = next;
}
function trace(raw, lab) {
  const resolve = new Map(live.value.nodes.filter(n => n.identity).map(n => [n.identity, n.address]));
  for (const report of reports.value || []) {
    if (!report.online) continue;
    const key = resolve.get(report.id) || (report.address && resolve.get(report.address)) || report.address || `id:${report.id}`;
    resolve.set(report.id, key);
    if (report.address) resolve.set(report.address, key);
  }
  const src = lab ? raw.src : resolve.get(raw.src) || raw.src;
  const dst = lab ? raw.dst : resolve.get(raw.dst) || raw.dst;
  const op = lab ? raw.op : raw.kind;
  const tone = lab ? raw.kind : raw.tone || "info";
  const visual = describeActivity(op, tone);
  const height = lab ? raw.data?.h ?? raw.data?.height ?? raw.data?.block?.header?.height : raw.height;
  const typeFor = id => {
    if (lab) {
      if (["W", "P"].includes(id)) return "client";
      if (/^M\d+$/.test(id)) return "miner";
      if (/^N\d+[AB]$/.test(id)) return "shard";
    }
    const prefix = id?.split(":")[0];
    return ["client", "miner", "shard"].includes(prefix) ? prefix : "p2p";
  };
  const endpoints = [typeFor(src), typeFor(dst)];
  const type = endpoints.find(role => role !== "p2p") || "p2p";
  const names = new Map(model.value.items.map(item => [item.id, item.name]));
  const label = id => names.get(id) || ({ W: "Клиент", P: "Тестовый пир", "client:wallet": "Клиент" })[id] || id;
  const route = src === dst ? label(src) : [src, dst].filter(Boolean).map(label).join(" → ");
  return {
    src, dst, op, type, route, height, visual, id: ++sequence, tone,
    at: lab ? raw.time * 1000 : raw.at,
    title: raw.title || visual?.title || operations[op] || op,
    text: lab ? raw.text : raw.message ||
      [raw.height == null ? "" : "Блок #" + raw.height, short(raw.ref)].filter(Boolean).join(" · "),
    raw,
  };
}
function runGraph(events, speed, options) {
  for (const event of events.filter(entry => entry.visual).slice(-16)) graph.value?.pulse(event, speed, options);
}
function scheduleRefresh() {
  if (liveRefreshTimer) return;
  liveRefreshTimer = setTimeout(() => {
    liveRefreshTimer = null;
    refreshLive();
  }, 350);
}
function refreshLive() {
  if (refreshInFlight) return refreshInFlight;
  refreshInFlight = Promise.allSettled(["/api/live", "/api/nodes", "/api/checks"].map(path => request(path)))
    .then(([state, telemetry, audit]) => {
      if (state.status === "fulfilled") {
        live.value = state.value;
        liveLoaded.value = true;
        const activeIndices = new Set((state.value.nodes || []).map(n => n.index));
        const nextDetails = { ...shardDetails.value };
        let pruned = false;
        for (const key of Object.keys(nextDetails)) {
          if (!activeIndices.has(Number(key))) {
            delete nextDetails[key];
            pruned = true;
          }
        }
        if (pruned) shardDetails.value = nextDetails;
      }
      if (telemetry.status === "fulfilled") reports.value = telemetry.value;
      if (audit.status === "fulfilled") {
        checks.value = audit.value;
        lastCheck.value = new Date();
      }
    })
    .finally(() => { refreshInFlight = null; });
  return refreshInFlight;
}
async function loadShardDetails(index) {
  if (index == null || loadingShardIndex.value === index) return;
  loadingShardIndex.value = index;
  try {
    const data = await request(`/api/live/nodes/${index}/shards?limit=48`);
    shardDetails.value = { ...shardDetails.value, [index]: data };
  } catch (error) {
    notify(error.message || "Не удалось прочитать данные шардов");
  } finally {
    if (loadingShardIndex.value === index) loadingShardIndex.value = null;
  }
}
async function inspectBlock(block) {
  const payload = { ...block, loading: false, full: null, error: null };
  showDetail("block", `Блок #${block.height}`, payload);
  if (!isPlan.value && block.localIndex != null && block.hash) {
    payload.loading = true;
    detail.value = { type: "block", title: `Блок #${block.height}`, payload: { ...payload } };
    try {
      const full = await request(`/api/live/nodes/${block.localIndex}/blocks/${block.hash}`);
      if (detail.value?.type === "block" && detail.value.payload.hash === block.hash) {
        detail.value = { ...detail.value, payload: { ...detail.value.payload, loading: false, full } };
      }
    } catch (error) {
      if (detail.value?.type === "block" && detail.value.payload.hash === block.hash) {
        detail.value = { ...detail.value, payload: { ...detail.value.payload, loading: false, error: error.message } };
      }
    }
  }
}
function receiveLive(event) {
  const data = JSON.parse(event.data);
  if (data.scenario) {
    applyLiveScenario(data.scenario);
    return;
  }
  if (data.refresh) {
    scheduleRefresh();
    return;
  }
  const entry = trace(data, false);
  liveLog.value = [...liveLog.value.slice(-499), entry];
  if (!isPlan.value) {
    runGraph([entry], 1);
    if (entry.visual && (!model.value.items.some(item => item.id === entry.src) ||
        !model.value.items.some(item => item.id === entry.dst))) scheduleRefresh();
  }
}
function receivePlan(event, auto) {
  const data = JSON.parse(event.data);
  const targetFrame = auto ? autoFrame : guidedFrame;
  const targetLog = auto ? autoLog : guidedLog;
  const targetConnection = auto ? autoConnection : labConnection;
  const prevStep = targetFrame.value.stepIndex;
  const reconnect = targetConnection.value !== "open" || targetFrame.value.case === data.case;
  targetFrame.value = data;
  if (data.reset && catalog[data.case]) (auto ? autoSelection : guidedSelection).value = data.case;
  const baseIndex = data.reset ? 0 : targetLog.value.length;
  const entries = data.events.map((raw, idx) => ({ ...trace(raw, true), stepIndex: baseIndex + idx }));
  targetLog.value = [...(data.reset ? [] : targetLog.value), ...entries];
  if (!(auto ? automatic.value : isLab.value)) return;
  if (data.reset) graph.value?.clear();
  if (entries.length) {
    runGraph(data.reset && reconnect ? [] : entries, data.speed);
  } else if (!auto && data.stepIndex != null && data.stepIndex !== prevStep && data.stepIndex >= 0) {
    const entry = targetLog.value[data.stepIndex];
    if (entry?.visual) runGraph([entry], Math.min(data.speed || 1, 1), { immediate: true });
  }
}

async function perform(action, task) {
  if (pending.value) return;
  pending.value = action;
  try {
    return await task();
  } catch (error) {
    notify(error.message || "Сервер недоступен");
  } finally {
    pending.value = "";
  }
}
function control(action, paused = false, step = null) {
  const params = new URLSearchParams({ mode: automatic.value ? "automatic" : "guided", paused });
  if (step != null) params.set("step", String(step));
  return perform(action, () => request("/api/control/" + action + "?" + params, "POST"));
}
function onKeydown(event) {
  if (!isLab.value || detail.value || pending.value) return;
  const tag = event.target?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (event.key === "ArrowLeft" && canStepBack.value) {
    event.preventDefault();
    control("prev");
  } else if (event.key === "ArrowRight" && canStepForward.value) {
    event.preventDefault();
    control("next");
  }
}
function applyLiveScenario(update) {
  const current = liveScenario.value;
  if (update.generation === current.generation && update.version < current.version) return;
  liveScenario.value = { ...current, ...update };
}
function startLiveScenario(payload) {
  if (payload.case === "demo") return preview(true);
  return perform("live-scenario", async () =>
    applyLiveScenario(await request("/api/checks/scenarios", "POST", payload)));
}
function stopLiveScenario() {
  return perform("stop-live-scenario", async () =>
    applyLiveScenario(await request("/api/checks/scenarios/stop", "POST")));
}
function toggleLive() {
  return perform("network", async () => {
    const action = allLocalRunning.value ? "stop" : "start";
    live.value = await request("/api/live/" + action, "POST");
    await refreshLive();
    for (const node of live.value.nodes || []) loadShardDetails(node.index);
  });
}
function toggleLocalNode(node) {
  return perform(`node-${node.index}`, async () => {
    const action = node.running ? "stop" : "start";
    live.value = await request(`/api/live/nodes/${node.index}/${action}`, "POST");
    await refreshLive();
    if (action === "start") {
      loadShardDetails(node.index);
      notify(`${node.id} включена`);
    } else {
      notify(`${node.id} отключена`);
    }
  });
}
function preview(demo = false) {
  return perform("preview", async () =>
    showDetail("transfer", "Подтверждение перевода", {
      ...await request("/api/checks/preview", "POST"), demo,
    }));
}
function send() {
  return perform("send", async () => {
    const { tx, demo } = detail.value.payload;
    try {
      if (demo) {
        applyLiveScenario(await request("/api/checks/scenarios/demo/" + tx, "POST"));
      } else {
        await request("/api/checks/send/" + tx, "POST");
        notify("Нода приняла перевод в мемпул");
      }
      closeDetail(false);
    } catch (error) {
      throw new Error(error.message + ". Проверьте статус по TxID.");
    } finally {
      await refreshLive();
    }
  });
}
function openLookup() {
  lookupAnswer.value = null;
  showDetail("lookup", "Запрос к внешней ноде");
}
function lookup() {
  if (!/^[\da-f]{64}$/i.test(lookupKey.value.trim())) {
    lookupAnswer.value = "Введите 64 шестнадцатеричных символа";
    return;
  }
  return perform("lookup", async () => {
    const tx = lookupMode.value === "transaction";
    lookupAnswer.value = await request("/api/remote?tx=" + tx + "&key=" + lookupKey.value.trim());
  });
}
function exportLog() {
  const output = isPlan.value ? { ...frame.value, events: labLog.value.map(event => event.raw) }
    : { network: live.value, events: liveLog.value.map(event => event.raw) };
  const url = URL.createObjectURL(new Blob([pretty(output)], { type: "application/json" }));
  const anchor = Object.assign(document.createElement("a"), { href: url, download: "pm-wallet-" + mode.value + ".json" });
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
watch(mode, () => {
  logFilter.value = "chain";
  graph.value?.clear();
  graph.value?.fit();
});
watch(liveConnection, async status => {
  if (status !== "open") return;
  try {
    applyLiveScenario(await request("/api/checks/scenarios"));
  } catch (error) {
    notify(error.message);
  }
});
function connect(url, status, receive) {
  const stream = new EventSource(url);
  stream.onopen = () => { status.value = "open"; };
  stream.onerror = () => { status.value = "retry"; };
  stream.onmessage = receive;
  return stream;
}
onMounted(() => {
  addEventListener("hashchange", modeChanged);
  addEventListener("keydown", onKeydown);
  liveStream = connect("/api/activity", liveConnection, receiveLive);
  labStream = connect("/api/events", labConnection, event => receivePlan(event, false));
  autoStream = connect("/api/events?mode=automatic", autoConnection, event => receivePlan(event, true));
  refreshLive();
  refreshTimer = setInterval(refreshLive, 2500);
});
onBeforeUnmount(() => {
  liveStream?.close();
  labStream?.close();
  autoStream?.close();
  removeEventListener("hashchange", modeChanged);
  removeEventListener("keydown", onKeydown);
  clearInterval(refreshTimer);
  clearTimeout(notifyTimer);
  clearTimeout(liveRefreshTimer);
});

</script>

<template>
<header class="topbar">
  <div class="topbar-inner">
    <a class="brand" href="#network" @click.prevent="selectMode('live')">
      <span class="brand-mark"><ui-icon name="boxes"></ui-icon></span>
      <span>PM Wallet</span>
    </a>
    <span class="top-divider"></span>
    <span class="top-label">Консоль блокчейна</span>
    <button class="button external" type="button" @click="openLookup">
      <ui-icon name="terminal"></ui-icon> <span>Запрос к ноде</span> <ui-icon name="arrow-up-right"></ui-icon>
    </button>
  </div>
</header>
<main class="shell">
  <section class="page-heading" aria-labelledby="page-title">
    <div>
      <h1 id="page-title">Обозреватель блокчейна</h1>
    </div>
    <ToggleGroupRoot type="single" :model-value="primaryMode" class="mode-switch" aria-label="Режим работы" @update:model-value="selectMode">
      <ToggleGroupItem value="scenarios">
        <ui-icon name="flask-conical"></ui-icon> Тестовая зона
      </ToggleGroupItem>
      <ToggleGroupItem value="automatic">
        <ui-icon name="radio"></ui-icon> Реальный блокчейн
      </ToggleGroupItem>
    </ToggleGroupRoot>
  </section>

  <section class="metrics" aria-label="Показатели сети">
    <article class="metric">
      <p>Ноды в графе</p><strong>{{ graphNodes.length }}</strong>
    </article>
    <article class="metric">
      <p>P2P-связи</p><strong>{{ p2pCount }}</strong>
    </article>
    <article class="metric">
      <p>Майнеры</p><strong>{{ isPlan ? graphMiners.length : `${activeMinerCount}/${graphMiners.length}` }}</strong>
    </article>
    <article class="metric">
      <p>Шарды</p><strong>{{ `${onlineShardCount}/${graphShards.length}` }}</strong>
    </article>
    <article class="metric">
      <p>Макс. высота</p><strong>{{ tipHeight }}</strong>
    </article>
  </section>

  <div class="workspace">
    <NetworkGraph ref="graph" :model="model" :node-count="graphNodes.length"
      :connection="connection" :is-lab="isPlan" :busy="busy" :paused="isLab && (frame.paused || !atLatest)"
      :latest="latestActivity" :inspected-event="inspectedEvent" :recent-events="recentEvents" :run="graphRun"
      @event="showDetail('event', $event.title, $event)" @inspect="inspect"
      @participants="showDetail('components', 'Участники графа')" />
    <aside class="card controls" aria-labelledby="actions-title">
      <header class="card-heading">
        <div class="card-title"><h2 id="actions-title">{{ isPlan ? 'Тест-план' : 'Проверки сети' }}</h2>
          <p>{{ isLab ? 'Пошаговое управление' : automatic ? 'Автоматический прогон PMWallet' : 'Состояние подключённых нод' }}</p>
        </div>
        <span class="metric-icon purple panel-icon"><ui-icon :name="isPlan ? 'flask-conical' : 'shield-check'"></ui-icon></span>
      </header>
      <ToggleGroupRoot v-if="!isLab" type="single" :model-value="mode" class="mode-switch network-switch"
        aria-label="Представление блокчейна" @update:model-value="selectMode">
        <ToggleGroupItem value="automatic">Прогон тест-плана</ToggleGroupItem>
        <ToggleGroupItem value="live">Подключённая сеть</ToggleGroupItem>
      </ToggleGroupRoot>
      <div v-if="isPlan" class="controls-content scenario-controls">
        <label class="field-label" for="case">Сценарий</label>
        <select id="case" v-model="selected" :disabled="busy || Boolean(pending)">
          <optgroup label="Сквозные">
              <option v-for="key in ['1', '2', '2b', '3', '4', 'nodes', 'all']" :key="key" :value="key">
                {{ ['all', 'nodes'].includes(key) ? '' : (key === '2b' ? '2б' : key) + '. ' }}{{ catalog[key][0] }}
              </option>
          </optgroup>
          <optgroup label="Интеграционные">
              <option v-for="key in ['i1', 'i2', 'i3', 'i4', 'i5']" :key="key" :value="key">{{ key.slice(1) }}. {{ catalog[key][0] }}</option>
          </optgroup>
        </select>
        <p class="scenario-description">{{ catalog[selected][1] }}</p>
        <div class="run-status" :class="scenarioStatus" role="status"><i></i>{{ scenarioLabel }}</div>
        <div class="toolbar run-controls">
          <button v-if="!automatic || !busy" type="button" class="button primary grow" :disabled="Boolean(pending) || connection !== 'open'" @click="control(busy ? (frame.paused ? 'resume' : 'pause') : selected)">
            <ui-icon :name="busy && !frame.paused ? 'pause' : 'play'"></ui-icon>
            {{ busy ? (frame.paused ? 'Продолжить' : 'Пауза') : 'Запустить сценарий' }}
          </button>
          <label v-if="isLab" class="speed-control">Скорость
          <select aria-label="Скорость сценария" :value="frame.speed + 'x'" :disabled="Boolean(pending)" @change="control($event.target.value)">
            <option v-for="item in speedOptions" :key="item.value" :value="item.value">{{ item.label }}</option>
          </select></label>
        </div>
        <div v-if="isLab && (busy || totalSteps > 0)" class="toolbar step-nav" aria-label="Навигация по шагам">
          <button type="button" class="button grow" :disabled="!canStepBack || Boolean(pending)" @click="control('prev')">
            <ui-icon name="skip-back"></ui-icon> Назад
          </button>
          <span class="step-counter" :title="`Шаг ${stepIndex + 1} из ${totalSteps}`">
            {{ totalSteps ? `${stepIndex + 1} / ${totalSteps}` : '—' }}
          </span>
          <button type="button" class="button grow" :disabled="!canStepForward || Boolean(pending)" @click="control('next')">
            Вперёд <ui-icon name="skip-forward"></ui-icon>
          </button>
        </div>
        <div v-if="busy" class="toolbar">
          <button type="button" class="button grow" :disabled="Boolean(pending)" @click="control('stop')">
            <ui-icon name="square"></ui-icon> Остановить
          </button>
        </div>
        <div v-else class="toolbar">
          <button type="button" class="button grow" :disabled="!labNodes.length" @click="inspectAudit">
            <ui-icon name="database"></ui-icon> Данные цепочки
          </button>
          <button type="button" class="button icon-button" title="Сбросить стенд" aria-label="Сбросить стенд" :disabled="Boolean(pending)" @click="control('reset')">
            <ui-icon name="rotate-ccw"></ui-icon>
          </button>
        </div>
        <button v-if="isLab && !busy" type="button" class="text-button plan-note"
          :disabled="Boolean(pending) || connection !== 'open'" @click="control(selected, true)">
          <ui-icon name="skip-forward" /> Начать по шагам
        </button>
        <p v-if="isLab && (busy || totalSteps > 0)" class="muted small plan-note">{{ !atLatest ? 'Просмотр истории шагов. Нажмите «Вперёд», «Назад» или клавиши ← / →.' : frame.paused && busy ? 'Нажимайте «Назад» и «Вперёд» (или ← / →) для перехода по шагам.' : busy ? 'Поставьте на паузу, замедлите скорость (0.25x / 0.5x) или нажмите «Назад».' : 'Сценарий завершён — можно перелистывать шаги кнопками «Назад» и «Вперёд».' }}</p>
        <section v-if="labEvidence" class="lab-evidence" aria-label="Наблюдения за цепочкой">
          <h3>Состояние цепочки</h3>
          <p class="muted small">Снимок {{ labNodes.length }} нод; во время разделения сети расхождение ожидаемо.</p>
          <div class="check-row" v-for="[label, ok] in [['Вершины совпадают', labEvidence.tips], ['UTXO и индекс совпадают', labEvidence.outputs], ['Эмиссия сходится', labEvidence.emission]]" :key="label">
            <span>{{ label }}</span><span class="check-result" :class="ok ? 'pass' : 'warn'">{{ ok ? 'Да' : 'Нет' }}</span>
          </div>
          <p v-if="labEvidence.transactions.length" class="muted small">Транзакции на {{ labNodes[0] }}</p>
          <div v-for="tx in labEvidence.transactions" :key="tx.name" class="check-row">
            <span>{{ tx.name }} · {{ operations[tx.status] || tx.status }}</span><span>{{ tx.count }} подтв. · {{ tx.hits }} в блоках</span>
          </div>
          <button type="button" class="text-button" @click="inspectAudit">Открыть данные всех нод</button>
        </section>
        <p v-if="automatic" class="muted small plan-note">Прогон использует отдельный genesis и собственные ноды, майнеры и шарды.</p>
      </div>
      <div v-else class="controls-content">
        <div class="local-nodes-section">
          <div class="local-nodes-head">
            <h3><ui-icon name="server"></ui-icon> Локальные ноды</h3>
            <button type="button" class="text-button live-toggle" :disabled="!liveLoaded || Boolean(pending)" @click="toggleLive">
              {{ allLocalRunning ? 'Выключить все' : 'Включить все' }}
            </button>
          </div>
          <div class="local-node-list">
            <div v-for="node in localNodesList" :key="node.index" class="local-node-row">
              <div class="local-node-info">
                <span class="local-node-dot" :class="node.running ? 'online' : 'offline'"></span>
                <div>
                  <strong>{{ node.id }}</strong>
                  <small>{{ node.running ? `Блок #${node.height ?? 0} · пиров ${node.sessions ?? 0}` : 'Отключена' }}</small>
                </div>
              </div>
              <button type="button" class="button local-node-btn" :class="{ primary: !node.running }"
                :disabled="!liveLoaded || Boolean(pending)" @click="toggleLocalNode(node)">
                <ui-icon :name="node.running ? 'power' : 'play'"></ui-icon>
                {{ node.running ? 'Выкл.' : 'Вкл.' }}
              </button>
            </div>
          </div>
        </div>
        <div v-if="localChecks.length" class="check-list">
          <div v-for="[label, ok] in localChecks" :key="label" class="check-row">
            <span>{{ label }}</span>
            <span class="check-result" :class="ok ? 'pass' : 'warn'">
              <ui-icon :name="ok ? 'check' : 'circle-alert'"></ui-icon>{{ ok ? 'Да' : 'Нет' }}
            </span>
          </div>
        </div>
        <p v-else class="muted small">{{ !liveLoaded ? 'Получаем данные…' : live.error || 'Для сверки включите обе локальные ноды.' }}</p>
        <div class="check-toolbar">
          <span v-if="lastCheck">Сверка в {{ formatTime.format(lastCheck) }}</span>
          <button type="button" class="text-button" @click="refreshLive"><ui-icon name="refresh-cw"></ui-icon> Обновить</button>
        </div>
        <LiveScenarioPanel :state="liveScenario" :available="live.running && connection === 'open'"
          :pending="Boolean(pending)" :last-tx="checks.tx" :wallet="checks.wallet" :wallet-ready="walletReady"
          @start="startLiveScenario" @stop="stopLiveScenario"
          @results="showDetail('live-scenarios', 'Результаты живой сети')" />
        <div class="wallet-section">
          <h3><ui-icon name="wallet"></ui-icon> Тестовый перевод</h3>
          <p v-if="!checks.wallet" class="muted small">{{ checks.error || 'Настройте кошелёк панели, чтобы отправить перевод через локальную ноду.' }}</p>
          <template v-else>
            <code class="wallet-address" :title="checks.wallet">{{ short(checks.wallet, 34) }}</code>
            <p v-if="checks.nodes.length" class="muted small">Баланс {{ checks.nodes[0].balance }}</p>
          </template>
          <button type="button" class="button primary full" :disabled="!checks.wallet || !walletReady || Boolean(pending)" @click="preview()">
            <ui-icon name="send"></ui-icon> Подготовить перевод
          </button>
          <button v-if="checks.tx" type="button" class="button full transaction-link" @click="showDetail('transaction', 'Последний перевод')">
            Статус {{ short(checks.tx, 19) }} <ui-icon name="chevron-right"></ui-icon>
          </button>
        </div>
      </div>
    </aside>
  </div>

  <ChainTree :sources="chainSources" :is-lab="isPlan" @inspect-block="inspectBlock" />

  <ShardPanel :is-lab="isPlan" :live-nodes="live.nodes" :reports="reports"
    :lab-nodes="frame.state.nodes || {}" :details-by-index="shardDetails" :loading-index="loadingShardIndex"
    @load-node="loadShardDetails" @inspect-block="inspectBlock" />

  <ActivityJournal :is-lab="isPlan" :event-count="activeLog.length" :visible-log="visibleLog"
    :filter="logFilter" :active-step-index="isLab ? stepIndex : -1" :can-jump="isLab && totalSteps > 0"
    @filter="logFilter = $event" @export="exportLog" @jump="control('goto', false, $event)"
    @inspect="showDetail('event', $event.title, $event)" />

  <DialogRoot :open="Boolean(detail)" @update:open="closeDetail">
    <DialogPortal :to="dialogTarget">
      <DialogOverlay class="dialog-backdrop" />
      <DialogContent class="detail-dialog" :class="{ 'audit-dialog': detail?.type === 'audit' }"
        :aria-describedby="undefined" @close-auto-focus="restoreDialogFocus">
        <header class="card-heading dialog-heading">
          <DialogTitle as="h2">{{ detail?.title }}</DialogTitle>
          <DialogClose class="button icon-button" aria-label="Закрыть"><ui-icon name="x"></ui-icon></DialogClose>
        </header>
        <div v-if="detail" class="dialog-content">
          <template v-if="detail.type === 'components'">
            <button class="component-row" v-for="item in model.items" :key="item.id" type="button" @click="inspect(item)">
              <ui-icon :name="roleIcons[item.type]"></ui-icon><b>{{ item.name }}</b><span>{{ item.note }}</span><ui-icon name="chevron-right"></ui-icon>
            </button>
          </template>
          <template v-if="detail.type === 'component'">
            <p class="detail-note"><ui-icon :name="roleIcons[detail.payload.type]"></ui-icon>{{ detail.payload.note }}</p>
            <div v-if="!isPlan && detail.payload.type === 'node' && detail.payload.data?.index" class="toolbar" style="margin-top: 10px;">
              <button type="button" class="button" :disabled="Boolean(pending)"
                @click="toggleLocalNode({ index: detail.payload.data.index, id: detail.payload.name, running: true }); closeDetail(false)">
                <ui-icon name="power"></ui-icon> Выключить {{ detail.payload.name }}
              </button>
            </div>
            <dl v-if="detail.payload.type === 'shard'" class="facts" style="margin-top: 10px;">
              <dt>Адрес</dt><dd><code>{{ detail.payload.data.endpoint || detail.payload.id }}</code></dd>
              <dt>Блоков</dt><dd>{{ detail.payload.data.blocksCount ?? detail.payload.data.blocks ?? '—' }}
                <template v-if="detail.payload.data.fork_blocks != null"> (основных {{ detail.payload.data.canonical_blocks }}, форков {{ detail.payload.data.fork_blocks }})</template>
              </dd>
              <dt>Сегменты</dt><dd>{{ (detail.payload.data.segments || []).join(', ') || '—' }}</dd>
              <template v-if="detail.payload.data.writes != null || detail.payload.data.reads != null">
                <dt>Операции</dt><dd>PutBlock: {{ detail.payload.data.writes ?? 0 }} · GetBlock: {{ detail.payload.data.reads ?? 0 }}</dd>
              </template>
            </dl>
            <pre>{{ pretty((model.items.find(item => item.id === detail.payload.id) || detail.payload).data) }}</pre>
          </template>
          <template v-if="detail.type === 'block'">
            <dl class="facts">
              <dt>Высота</dt><dd>#{{ detail.payload.height }}</dd>
              <dt>Ветвь</dt>
              <dd>
                <span class="chain-badge" :class="detail.payload.main ? 'main' : 'fork'">
                  {{ detail.payload.main ? 'Основная цепочка' : 'Боковая ветвь (форк)' }}
                </span>
              </dd>
              <dt>Хеш</dt><dd><code>{{ detail.payload.hash }}</code></dd>
              <dt>Родитель</dt><dd><code>{{ detail.payload.prev || detail.payload.prev_hash || '0'.repeat(64) }}</code></dd>
              <template v-if="detail.payload.nodes?.length">
                <dt>Ноды</dt><dd>{{ detail.payload.nodes.join(', ') }}</dd>
              </template>
              <template v-if="detail.payload.tips?.length">
                <dt>Вершина у</dt><dd>{{ detail.payload.tips.join(', ') }}</dd>
              </template>
              <template v-if="detail.payload.shards?.length">
                <dt>Шард</dt><dd><code>{{ detail.payload.shards.join(', ') }}</code></dd>
              </template>
              <template v-if="detail.payload.full">
                <dt>Размер</dt><dd>{{ detail.payload.full.size }} B</dd>
                <dt>Транзакции</dt><dd>{{ detail.payload.full.transactions_count }}</dd>
              </template>
            </dl>
            <p v-if="detail.payload.loading" class="muted small">Загружаем тело блока с шарда…</p>
            <p v-if="detail.payload.error" class="dialog-notice">{{ detail.payload.error }}</p>
            <pre v-if="detail.payload.full">{{ pretty(detail.payload.full.block) }}</pre>
            <pre v-else-if="detail.payload.tx">{{ pretty({ hash: detail.payload.hash, prev: detail.payload.prev, nonce: detail.payload.nonce, transactions: detail.payload.tx }) }}</pre>
          </template>
          <template v-if="detail.type === 'event'">
            <p>{{ detail.payload.route }} · {{ formatTime.format(detail.payload.at) }}</p>
            <p>{{ detail.payload.text }}</p>
            <pre>{{ pretty(detail.payload.raw) }}</pre>
          </template>
          <template v-if="detail.type === 'transfer'">
            <dl class="facts">
              <dt>Сумма</dt><dd>{{ detail.payload.amount }}</dd>
              <dt>Отправитель</dt><dd><code>{{ detail.payload.sender }}</code></dd>
              <dt>Получатель</dt><dd><code>{{ detail.payload.recipient }}</code></dd>
              <dt>Genesis</dt><dd><code>{{ detail.payload.genesis }}</code></dd>
              <dt>TxID</dt><dd><code>{{ detail.payload.tx }}</code></dd>
            </dl>
            <button class="button primary" :disabled="Boolean(pending)" @click="send">
              <ui-icon name="send"></ui-icon> {{ detail.payload.demo ? 'Отправить и показать на графе' : 'Отправить перевод' }}
            </button>
          </template>
          <template v-if="detail.type === 'transaction'">
            <code>{{ checks.tx }}</code>
            <p v-for="node in checks.nodes" :key="node.id">{{ node.id }} · {{ operations[node.status] || node.status }} · подтверждений {{ node.confirmations }}</p>
          </template>
          <template v-if="detail.type === 'live-scenarios'">
            <p v-if="liveScenario.tx">TxID <code>{{ liveScenario.tx }}</code></p>
            <details class="live-result" v-for="row in liveScenario.results" :key="row.case">
              <summary>
                <strong>{{ liveScenario.catalog.find(item => item.id === row.case)?.title }}</strong>
                <span :class="row.status">{{ { passed: 'Пройдено', inconclusive: 'Нет данных', failed: 'Ошибка' }[row.status] }}</span>
              </summary>
              <p>{{ row.message }}</p>
              <pre v-if="Object.keys(row.data).length">{{ pretty(row.data) }}</pre>
            </details>
          </template>
          <form v-if="detail.type === 'lookup'" class="lookup-form" @submit.prevent="lookup">
            <code>node.pmwallet.m-xim.ru:443</code>
            <select v-model="lookupMode" aria-label="Тип запроса"><option value="balance">Баланс адреса</option><option value="transaction">Статус транзакции</option></select>
            <input v-model="lookupKey" aria-label="Адрес или TxID" placeholder="Адрес или TxID · 64 hex-символа" autocomplete="off">
            <button class="button primary" type="submit" :disabled="Boolean(pending)">Запросить</button>
            <pre v-if="lookupAnswer">{{ typeof lookupAnswer === 'string' ? lookupAnswer : pretty(lookupAnswer) }}</pre>
          </form>
          <ChainAudit v-if="detail.type === 'audit'" :nodes="frame.state.nodes || {}" />
          <p v-if="notice" class="dialog-notice" role="status">{{ notice }}</p>
        </div>
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
  <Transition name="toast">
    <div v-if="notice && !detail" class="toast" role="status">{{ notice }}</div>
  </Transition>
</main>
</template>
