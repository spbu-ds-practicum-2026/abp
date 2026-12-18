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
  run: Object,
});
const emit = defineEmits(["inspect", "participants", "event"]);
const stage = ref(null);
const compact = ref(false);
const motionPreference = matchMedia("(prefers-reduced-motion: reduce)");
const reducedMotion = ref(motionPreference.matches);
const activity = shallowReactive(new Map());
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

function flowEdge(link, packets = []) {
  const { src, dst } = link || packets.at(-1);
  const from = positions.value.get(src), to = positions.value.get(dst);
  const x = to.x - from.x, y = to.y - from.y;
  const arc = !compact.value && link?.type === "p2p" && y === 0 && Math.abs(x) > 200;
  const side = arc ? Position.Top : Math.abs(x) > Math.abs(y)
    ? x > 0 ? Position.Right : Position.Left
    : y > 0 ? Position.Bottom : Position.Top;
  const role = link?.type === "p2p" ? "node" : link?.type ||
    [items.value.get(src).type, items.value.get(dst).type].find(type => type !== "node") || "node";
  return {
    id: edgeKey(src, dst),
    source: src, target: dst,
    sourceHandle: "out-" + side, targetHandle: "in-" + (arc ? side : opposite[side]),
    type: "traffic",
    data: {
      arc,
      motion: !props.paused && !reducedMotion.value,
      showLabel: packets.some(packet => packet.id === [...activity.keys()].at(-1)),
      packets: packets.map(packet => ({ ...packet, reverse: packet.src !== src })),
    },
    style: {
      stroke: roles[role].color,
      strokeWidth: 1.25,
      opacity: link?.offline ? .22 : .45,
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
    traffic.set(key, [...(traffic.get(key) || []).slice(-2), event]);
    if (!links.has(key)) links.set(key, null);
  }
  return [...links].map(([key, link]) => flowEdge(link, traffic.get(key)));
});

const arrivals = computed(() => new Map([...activity.values()].map(event => [event.dst, event])));
const runActors = computed(() => new Set(props.run?.actors));

function pulse(event, speed) {
  if (!event.visual || !event.src || !event.dst) return;
  if (activity.size >= 8) {
    const [oldest, packet] = activity.entries().next().value;
    clearTimeout(packet.timer);
    activity.delete(oldest);
  }
  const travel = Math.max(360, Math.round(960 / speed));
  const delay = event.src === event.dst || props.paused || reducedMotion.value ? 0 : travel * .82;
  const timer = setTimeout(() => activity.delete(event.id), Math.max(travel, delay + 450));
  activity.set(event.id, { ...event, travel, delay, timer });
}
function clear() {
  for (const event of activity.values()) clearTimeout(event.timer);
  activity.clear();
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
        <p>{{ isLab ? 'Сеть PMWallet для тест-плана' : 'Перетаскивайте узлы, чтобы изменить расположение' }}</p>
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
            :class="{ offline: data.offline, 'in-run': runActors.has(data.id) }"
            :style="{ '--actor-color': roles[data.type].color }" @click.stop="emit('inspect', data)">
            <span class="participant-icon"><ui-icon :name="roles[data.type].icon" /></span>
            <span class="participant-label"><strong :title="data.name">{{ data.name }}</strong><small>{{ data.note }}</small></span>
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
    <button v-if="latest" type="button" class="graph-operation" @click="emit('event', latest)"
      :style="{ '--signal-color': latest.visual.color }">
      <code>{{ latest.visual.tag }}</code>
      <span class="graph-operation-name">{{ latest.title }}<template v-if="latest.height != null"> #{{ latest.height }}</template></span>
      <span class="graph-operation-route">{{ latest.route }}</span>
      <ui-icon name="chevron-right" />
    </button>
    <p v-else class="graph-operation graph-idle">Ожидание операций</p>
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
