<script setup>
import {
  Background, ControlButton, Controls, Handle, Position,
  VueFlow, setupVueFlow,
} from "@xyflow/vue";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowReactive, watch } from "vue";
import { graphPositions } from "./network.js";
import TrafficEdge from "./TrafficEdge.vue";
import GraphRun from "./GraphRun.vue";

const props = defineProps({
  model: { type: Object, required: true },
  nodeCount: Number,
  connection: String,
  isLab: Boolean,
  busy: Boolean,
  paused: Boolean,
  latest: Object,
  inspectedEvent: Object,
  recentEvents: { type: Array, default: () => [] },
  run: Object,
});
const emit = defineEmits(["inspect", "participants", "event"]);
const stage = ref(null);
const compact = ref(false);
const motionPreference = matchMedia("(prefers-reduced-motion: reduce)");
const reducedMotion = ref(motionPreference.matches);

const activity = shallowReactive(new Map());
const edgeHeat = shallowReactive(new Map());
const nodeBadges = shallowReactive(new Map());
const senderPulses = shallowReactive(new Map());
const pendingQueue = [];
let drainTimer = null;
let lastLaunchAt = 0;
let badgeSeq = 0;
let prevItems = new Map();

const { fitView } = setupVueFlow();
const fitOptions = computed(() => ({ padding: compact.value ? 14 : 24, maxZoom: 1.22 }));
const fit = () => fitView(fitOptions.value);

const roles = {
  node: { label: "Нода", icon: "server", color: "#8bb3ff" },
  wallet: { label: "Адрес", icon: "wallet", color: "#70d5b1" },
  client: { label: "Клиент", icon: "wallet", color: "#7cead4" },
  miner: { label: "Майнер", icon: "zap", color: "#ffb274" },
  shard: { label: "Шард", icon: "database", color: "#c5a5ff" },
};
const directions = [Position.Top, Position.Right, Position.Bottom, Position.Left];
const opposite = {
  [Position.Top]: Position.Bottom, [Position.Right]: Position.Left,
  [Position.Bottom]: Position.Top, [Position.Left]: Position.Right,
};
const labels = {
  "controls.zoomIn.ariaLabel": "Приблизить",
  "controls.zoomOut.ariaLabel": "Отдалить",
  "controls.fitView.ariaLabel": "Вписать граф",
};
// Keep manual positions when live snapshots replace node data.
const moved = shallowReactive(new Map());
const positions = computed(() => {
  const layout = graphPositions(props.model.items, compact.value);
  for (const [id, position] of moved) if (layout.has(id)) layout.set(id, position);
  return layout;
});
function rememberDrag({ node }) {
  moved.set(node.id, { ...node.position });
}
const nodes = computed(() => props.model.items.map(item => ({
  id: item.id,
  type: "participant",
  position: positions.value.get(item.id),
  data: item,
  ariaLabel: item.name + " · " + item.note,
})));
const items = computed(() => new Map(props.model.items.map(item => [item.id, item])));
const edgeKey = (src, dst) => JSON.stringify([src, dst].sort());

function setNodeBadge(nodeId, text, color, duration = 2100) {
  if (!nodeId || !text) return;
  const existing = nodeBadges.get(nodeId);
  if (existing) clearTimeout(existing.timer);
  const id = ++badgeSeq;
  const timer = setTimeout(() => {
    if (nodeBadges.get(nodeId)?.id === id) nodeBadges.delete(nodeId);
  }, duration);
  nodeBadges.set(nodeId, { id, text, color, timer });
}

function setSenderPulse(nodeId, color, duration = 900) {
  if (!nodeId) return;
  const existing = senderPulses.get(nodeId);
  if (existing) clearTimeout(existing.timer);
  const id = ++badgeSeq;
  const timer = setTimeout(() => {
    if (senderPulses.get(nodeId)?.id === id) senderPulses.delete(nodeId);
  }, duration);
  senderPulses.set(nodeId, { id, color, timer });
}

function setEdgeHeat(key, event, duration = 1800) {
  const existing = edgeHeat.get(key);
  if (existing) clearTimeout(existing.timer);
  const count = existing && existing.op === event.op && existing.src === event.src &&
    Date.now() - existing.updatedAt < 800
    ? (existing.count || 1) + (event.count || 1)
    : (event.count || 1);
  const timer = setTimeout(() => edgeHeat.delete(key), duration);
  edgeHeat.set(key, { ...event, count, updatedAt: Date.now(), timer });
}

function itemMetrics(item) {
  const data = item.data || {};
  return {
    type: item.type,
    height: data.height ?? null,
    tip: data.tip || data.hash || null,
    mempool: data.mempool ?? data.pool?.length ?? null,
    blocks: data.blocksCount ?? (Array.isArray(data.blocks) ? data.blocks.length : data.blocks ?? null),
    writes: data.writes ?? null,
    reads: data.reads ?? null,
    offline: Boolean(item.offline),
    active: Boolean(data.active ?? (!item.idle && item.type === "miner")),
    submitted: data.submitted ?? data.mined ?? null,
  };
}

watch(() => props.model.items, list => {
  const hadPrevious = prevItems.size > 0;
  const nextMap = new Map();
  for (const item of list) {
    const cur = itemMetrics(item);
    nextMap.set(item.id, cur);
    const prev = prevItems.get(item.id);
    if (!prev) {
      if (hadPrevious && item.type === "node") setNodeBadge(item.id, "Подключена", "#8ce1bc", 2400);
      continue;
    }
    if (item.type === "node") {
      if (cur.height != null && prev.height != null) {
        if (cur.height > prev.height) {
          const delta = cur.height - prev.height;
          setNodeBadge(item.id, delta === 1 ? "Блок #" + cur.height : "+" + delta + " блока", "#a9c5ff", 2200);
        } else if (cur.height < prev.height || (cur.tip && prev.tip && cur.tip !== prev.tip)) {
          setNodeBadge(item.id, "REORG #" + cur.height, "#f4a48f", 2600);
        }
      }
      if (cur.mempool != null && prev.mempool != null && cur.mempool > prev.mempool) {
        setNodeBadge(item.id, "Пул +" + (cur.mempool - prev.mempool), "#8ce1bc", 1900);
      }
    } else if (item.type === "shard") {
      if (cur.offline !== prev.offline) {
        setNodeBadge(item.id, cur.offline ? "Офлайн" : "Онлайн", cur.offline ? "#f4a48f" : "#8ce1bc", 2400);
      } else if (cur.blocks != null && prev.blocks != null && cur.blocks > prev.blocks) {
        setNodeBadge(item.id, "+" + (cur.blocks - prev.blocks) + " на шард", "#c5aff5", 2000);
      } else if (cur.writes != null && prev.writes != null && cur.writes > prev.writes) {
        setNodeBadge(item.id, "WRITE ×" + (cur.writes - prev.writes), "#c5aff5", 1900);
      } else if (cur.reads != null && prev.reads != null && cur.reads > prev.reads) {
        setNodeBadge(item.id, "READ ×" + (cur.reads - prev.reads), "#c5aff5", 1900);
      }
    } else if (item.type === "miner") {
      if (cur.submitted != null && prev.submitted != null && cur.submitted > prev.submitted) {
        setNodeBadge(item.id, "Добыт блок", "#ffb274", 2200);
      } else if (cur.active && !prev.active) {
        setNodeBadge(item.id, "Поиск PoW", "#ffb274", 2100);
      }
    }
  }
  prevItems = nextMap;
});

function flowEdge(link, packets = [], heat = null, inspected = null) {
  const refEvent = packets.at(-1) || inspected || heat;
  const { src, dst } = link || refEvent;
  const from = positions.value.get(src), to = positions.value.get(dst);
  const x = to.x - from.x, y = to.y - from.y;
  const arc = !compact.value && link?.type === "p2p" && Math.abs(y) < 10 && Math.abs(x) > 280;
  const side = arc ? Position.Top : Math.abs(x) > Math.abs(y)
    ? x > 0 ? Position.Right : Position.Left
    : y > 0 ? Position.Bottom : Position.Top;
  const role = link?.type === "p2p" ? "node" : link?.type ||
    [items.value.get(src)?.type, items.value.get(dst)?.type].find(type => type && type !== "node") || "node";
  const hasTraffic = Boolean(packets.length || heat || inspected);
  return {
    id: edgeKey(src, dst),
    source: src, target: dst,
    sourceHandle: "out-" + side, targetHandle: "in-" + (arc ? side : opposite[side]),
    type: "traffic",
    data: {
      arc,
      motion: !props.paused && !reducedMotion.value,
      showLabel: hasTraffic,
      heat: heat ? { ...heat, reverse: heat.src !== src } : null,
      inspected: inspected ? { ...inspected, reverse: inspected.src !== src } : null,
      packets: packets.map(packet => ({ ...packet, reverse: packet.src !== src })),
    },
    style: {
      stroke: roles[role]?.color || "#8bb3ff",
      strokeWidth: role === "node" ? 1.5 : 1.35,
      opacity: link?.offline ? .22 : link?.idle ? .26 : role === "node" ? .55 : .5,
      strokeDasharray: role === "node" ? undefined : "4 5",
    },
  };
}

const edges = computed(() => {
  const links = new Map(props.model.links.map(link => [edgeKey(link.src, link.dst), link]));
  const traffic = new Map();
  for (const event of activity.values()) {
    if (event.src === event.dst || !items.value.has(event.src) || !items.value.has(event.dst)) continue;
    const key = edgeKey(event.src, event.dst);
    traffic.set(key, [...(traffic.get(key) || []).slice(-3), event]);
    if (!links.has(key)) links.set(key, null);
  }
  for (const [key, heat] of edgeHeat) {
    if (heat.src === heat.dst || !items.value.has(heat.src) || !items.value.has(heat.dst)) continue;
    if (!links.has(key)) links.set(key, null);
  }
  let inspectedKey = null;
  const inspected = props.inspectedEvent;
  if (inspected?.visual && inspected.src && inspected.dst && inspected.src !== inspected.dst &&
      items.value.has(inspected.src) && items.value.has(inspected.dst)) {
    inspectedKey = edgeKey(inspected.src, inspected.dst);
    if (!links.has(inspectedKey)) links.set(inspectedKey, null);
  }
  return [...links].map(([key, link]) => flowEdge(
    link,
    traffic.get(key),
    edgeHeat.get(key) || null,
    key === inspectedKey ? inspected : null,
  ));
});

const arrivals = computed(() => new Map([...activity.values()].map(event => [event.dst, event])));
const runActors = computed(() => new Set(props.run?.actors));
const inspectedActors = computed(() => {
  const ev = props.inspectedEvent;
  if (!ev?.visual) return new Set();
  return new Set([ev.src, ev.dst].filter(Boolean));
});

const displayOperation = computed(() => props.inspectedEvent?.visual ? props.inspectedEvent : props.latest);
const recentTrail = computed(() => {
  const collapsed = [];
  for (const ev of props.recentEvents.filter(item => item?.visual).slice(-12)) {
    const prev = collapsed.at(-1);
    if (prev && prev.op === ev.op && prev.src === ev.src && prev.dst === ev.dst) {
      prev.count += 1;
      prev.event = ev;
    } else {
      collapsed.push({ key: ev.id, event: ev, count: 1, op: ev.op, src: ev.src, dst: ev.dst });
    }
  }
  return collapsed.slice(-4).reverse();
});

function launch(event, speed) {
  lastLaunchAt = Date.now();
  const effectiveSpeed = Math.max(0.25, speed || 1);
  const travel = Math.min(1300, Math.max(420, Math.round(920 / Math.min(effectiveSpeed, 3))));
  const delay = event.src === event.dst || props.paused || reducedMotion.value ? 0 : Math.round(travel * .78);
  const linger = Math.max(travel + 380, delay + 620);

  if (activity.size >= 24) {
    const [oldest, packet] = activity.entries().next().value;
    clearTimeout(packet.timer);
    activity.delete(oldest);
  }
  const timer = setTimeout(() => activity.delete(event.id), linger);
  const entry = { ...event, count: event.count || 1, travel, delay, launchedAt: lastLaunchAt, timer };
  activity.set(event.id, entry);

  if (event.src !== event.dst) {
    setEdgeHeat(edgeKey(event.src, event.dst), entry, Math.max(1850, linger + 750));
    setSenderPulse(event.src, event.visual.color, Math.max(950, travel));
  }
  const badgeParts = [event.visual.tag];
  if (event.height != null) badgeParts.push("#" + event.height);
  if (entry.count > 1) badgeParts.push("×" + entry.count);
  setNodeBadge(event.dst, badgeParts.join(" "), event.visual.color, Math.max(2000, linger + 800));
}

function scheduleDrain() {
  if (drainTimer || !pendingQueue.length) return;
  const next = pendingQueue[0];
  const stagger = Math.min(130, Math.max(45, Math.round(115 / Math.max(0.5, next.speed || 1))));
  const wait = Math.max(16, stagger - (Date.now() - lastLaunchAt));
  drainTimer = setTimeout(() => {
    drainTimer = null;
    const item = pendingQueue.shift();
    if (item) launch(item.event, item.speed);
    if (pendingQueue.length) scheduleDrain();
  }, wait);
}

function pulse(event, speed = 1, options = {}) {
  if (!event?.visual || !event.src || !event.dst) return;
  const now = Date.now();
  if (!options.immediate) {
    // Coalesce identical bursts in flight or queued so fast changes remain readable.
    for (const queued of pendingQueue) {
      if (queued.event.src === event.src && queued.event.dst === event.dst && queued.event.op === event.op) {
        queued.event = { ...event, count: (queued.event.count || 1) + 1 };
        return;
      }
    }
    for (const [id, active] of activity) {
      if (active.src === event.src && active.dst === event.dst && active.op === event.op &&
          now - active.launchedAt < 320) {
        clearTimeout(active.timer);
        const count = (active.count || 1) + 1;
        const linger = Math.max(active.travel + 420, active.delay + 680);
        const timer = setTimeout(() => activity.delete(id), linger);
        const updated = { ...active, ...event, id, count, launchedAt: now, timer };
        activity.set(id, updated);
        if (event.src !== event.dst) setEdgeHeat(edgeKey(event.src, event.dst), updated, Math.max(1950, linger + 800));
        const badgeParts = [event.visual.tag];
        if (event.height != null) badgeParts.push("#" + event.height);
        badgeParts.push("×" + count);
        setNodeBadge(event.dst, badgeParts.join(" "), event.visual.color, 2100);
        return;
      }
    }
    const stagger = Math.min(130, Math.max(45, Math.round(115 / Math.max(0.5, speed || 1))));
    if (pendingQueue.length > 0 || now - lastLaunchAt < stagger) {
      if (pendingQueue.length >= 6) pendingQueue.shift();
      pendingQueue.push({ event, speed });
      scheduleDrain();
      return;
    }
  }
  launch(event, speed);
}

function clear() {
  clearTimeout(drainTimer);
  drainTimer = null;
  pendingQueue.length = 0;
  for (const event of activity.values()) clearTimeout(event.timer);
  activity.clear();
  for (const heat of edgeHeat.values()) clearTimeout(heat.timer);
  edgeHeat.clear();
  for (const badge of nodeBadges.values()) clearTimeout(badge.timer);
  nodeBadges.clear();
  for (const pulse of senderPulses.values()) clearTimeout(pulse.timer);
  senderPulses.clear();
  prevItems = new Map();
}

async function fullscreen() {
  if (document.fullscreenElement) await document.exitFullscreen();
  else if (stage.value.requestFullscreen) await stage.value.requestFullscreen();
}

const layoutKey = computed(() => JSON.stringify([compact.value, ...props.model.items.map(item => item.id)]));
watch(layoutKey, async () => {
  const current = new Set(props.model.items.map(item => item.id));
  for (const id of moved.keys()) if (!current.has(id)) moved.delete(id);
  await nextTick();
  if (nodes.value.length && !moved.size) await fit();
});

const observer = new ResizeObserver(([entry]) => {
  compact.value = entry.contentRect.width < 470;
});
const updateMotion = event => { reducedMotion.value = event.matches; };
onMounted(() => {
  observer.observe(stage.value);
  motionPreference.addEventListener("change", updateMotion);
});
onBeforeUnmount(() => {
  observer.disconnect();
  motionPreference.removeEventListener("change", updateMotion);
  clear();
});
defineExpose({ pulse, clear, fit });
</script>

<template>
  <section class="graph-card" ref="stage" aria-labelledby="graph-title">
    <header class="card-heading graph-heading">
      <div class="card-title">
        <h2 id="graph-title">Граф сети</h2>
        <p>{{ isLab ? 'Ноды, майнеры и шарды тест-плана' : 'Ноды, майнеры и шарды · перетаскивайте узлы' }}</p>
      </div>
      <span class="status-chip" :class="connection === 'open' ? 'online' : 'waiting'">
        <i></i>{{ connection === 'open' ? 'Поток подключён' : connection === 'retry' ? 'Переподключение' : 'Подключение' }}
      </span>
    </header>
    <GraphRun v-if="run" :run="run" />
    <div class="graph-stage">
      <VueFlow :nodes="nodes" :edges="edges" force-color-mode="dark" :min-zoom=".025" :max-zoom="3"
        :fit-view="true" :fit-view-options="fitOptions" :node-origin="[.5, .5]"
        :nodes-draggable="true" :node-drag-threshold="4" @node-drag="rememberDrag" @node-drag-stop="rememberDrag"
        :nodes-connectable="false" :nodes-focusable="false"
        :edges-focusable="false" :elements-selectable="false"
        :aria-label-config="labels" :delete-key-code="null">
        <Background variant="dots" :gap="19" :size="1" color="#668b866b" bg-color="transparent" />
        <Controls v-if="nodeCount" position="top-right" :show-interactive="false" :fit-view-options="fitOptions">
          <ControlButton label="Полноэкранный режим" @click="fullscreen">
            <ui-icon name="maximize" />
          </ControlButton>
        </Controls>
        <template #edge-traffic="edge">
          <TrafficEdge v-bind="edge" />
        </template>
        <template #node-participant="{ data }">
          <button type="button" class="participant nopan"
            :class="{
              offline: data.offline,
              idle: data.idle,
              'active-miner': data.type === 'miner' && !data.idle && !isLab,
              'in-run': runActors.has(data.id),
              'is-inspected': inspectedActors.has(data.id),
              'is-sending': senderPulses.has(data.id),
            }"
            :style="{
              '--actor-color': roles[data.type].color,
              '--pulse-color': senderPulses.get(data.id)?.color || nodeBadges.get(data.id)?.color || roles[data.type].color,
            }"
            @click.stop="emit('inspect', data)">
            <span class="participant-icon"><ui-icon :name="roles[data.type].icon" /></span>
            <span class="participant-label">
              <span class="participant-head">
                <strong :title="data.name">{{ data.name }}</strong>
                <span v-if="data.meta" class="participant-meta">{{ data.meta }}</span>
              </span>
              <small>{{ data.note }}</small>
            </span>
            <span v-if="nodeBadges.has(data.id)" :key="nodeBadges.get(data.id).id" class="participant-badge"
              :style="{ '--signal-color': nodeBadges.get(data.id).color }" aria-hidden="true">
              {{ nodeBadges.get(data.id).text }}
            </span>
            <span v-if="arrivals.has(data.id)" :key="arrivals.get(data.id).id" class="participant-arrival"
              :style="{ '--signal-color': arrivals.get(data.id).visual.color, '--arrival-delay': arrivals.get(data.id).delay + 'ms' }"
              aria-hidden="true"></span>
          </button>
          <template v-for="direction in directions" :key="direction">
            <Handle :id="'out-' + direction" type="source" :position="direction" :connectable="false" class="participant-handle" />
            <Handle :id="'in-' + direction" type="target" :position="direction" :connectable="false" class="participant-handle" />
          </template>
        </template>
      </VueFlow>
      <div v-if="!nodeCount" class="empty-graph">
        <ui-icon name="network" />
        <strong>{{ isLab && busy ? 'Запускаем ноды и шарды' : 'Нет активных нод' }}</strong>
        <span>{{ isLab ? 'Граф появится после инициализации цепочки.' : 'Запустите локальные ноды или подключите телеметрию.' }}</span>
      </div>
    </div>
    <button v-if="displayOperation" type="button" class="graph-operation" @click="emit('event', displayOperation)"
      :style="{ '--signal-color': displayOperation.visual.color }">
      <code>{{ displayOperation.visual.tag }}</code>
      <span class="graph-operation-name">{{ displayOperation.title }}<template v-if="displayOperation.height != null"> #{{ displayOperation.height }}</template></span>
      <span class="graph-operation-route">{{ displayOperation.route }}</span>
      <ui-icon name="chevron-right" />
    </button>
    <p v-else class="graph-operation graph-idle">Ожидание операций</p>
    <div v-if="recentTrail.length > 1" class="graph-trail" aria-label="Последние операции">
      <button v-for="item in recentTrail" :key="item.key" type="button" class="trail-chip"
        :style="{ '--signal-color': item.event.visual.color }" @click="emit('event', item.event)">
        <code>{{ item.event.visual.tag }}</code>
        <span>{{ item.event.title }}<template v-if="item.event.height != null"> #{{ item.event.height }}</template></span>
        <b v-if="item.count > 1">×{{ item.count }}</b>
      </button>
    </div>
    <footer class="graph-footer">
      <div class="legend">
        <span v-for="(role, key) in roles" :key="key" :style="{ '--role': role.color }"><i></i>{{ role.label }}</span>
      </div>
      <button type="button" class="text-button graph-components" :disabled="!model.items.length" @click="emit('participants')">
        <ui-icon name="list" /> Участники
      </button>
    </footer>
  </section>
</template>
