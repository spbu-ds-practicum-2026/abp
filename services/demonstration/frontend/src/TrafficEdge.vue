<script setup>
import { BaseEdge, getSmoothStepPath, getStraightPath } from "@xyflow/vue";
import { computed } from "vue";

defineOptions({ inheritAttrs: false });

const props = defineProps({
  id: String,
  sourceX: Number,
  sourceY: Number,
  targetX: Number,
  targetY: Number,
  sourcePosition: String,
  targetPosition: String,
  style: Object,
  data: { type: Object, required: true },
});

// Vue Flow keeps path geometry in sync with its viewport and connection handles.
const geometry = computed(() => props.data.arc
  ? getSmoothStepPath({ ...props, offset: 32, borderRadius: 16 })
  : getStraightPath(props));
const path = computed(() => geometry.value[0]);
const activeItem = computed(() => props.data.packets.at(-1) || props.data.inspected || props.data.heat || null);
const activeColor = computed(() => activeItem.value?.visual?.color || "#8bb3ff");
const labelText = computed(() => {
  const item = activeItem.value;
  if (!item) return "";
  const parts = [item.title || item.visual?.title || item.op];
  if (item.height != null) parts.push("#" + item.height);
  if (item.count > 1) parts.push("×" + item.count);
  return parts.join(" ");
});
const labelWidth = computed(() => Math.max(56, labelText.value.length * 7.2 + 18));
const directionAngle = computed(() => {
  const item = activeItem.value;
  const reverse = Boolean(item?.reverse);
  const dx = reverse ? props.sourceX - props.targetX : props.targetX - props.sourceX;
  const dy = reverse ? props.sourceY - props.targetY : props.targetY - props.sourceY;
  return (Math.atan2(dy, dx) * 180) / Math.PI;
});
const started = new WeakSet();
function start(animation) {
  if (!animation?.beginElement || started.has(animation)) return;
  started.add(animation);
  requestAnimationFrame(() => {
    if (animation.isConnected) animation.beginElement();
  });
}
</script>

<template>
  <BaseEdge :id="id" :path="path" :interaction-width="0" :style="style" />
  <g v-if="activeItem" aria-hidden="true" class="traffic-overlay" :class="{ 'is-heat': !data.packets.length && !data.inspected }">
    <path :d="path" fill="none" :stroke="activeColor" class="traffic-route-glow" />
    <path :d="path" fill="none" :stroke="activeColor" class="traffic-route" />
    <g v-if="data.showLabel && labelText" :transform="`translate(${geometry[1]}, ${geometry[2] - 12})`">
      <rect :x="-labelWidth / 2" y="-15" :width="labelWidth" height="22" rx="6"
        class="traffic-label-bg" :style="{ stroke: activeColor }" />
      <text text-anchor="middle" class="traffic-label">{{ labelText }}</text>
    </g>
    <template v-if="data.motion && data.packets.length">
      <g v-for="packet in data.packets" :key="packet.id" class="traffic-packet"
        :data-packet="packet.visual.mark" :fill="packet.visual.color" opacity="0">
        <animateMotion :ref="start" begin="indefinite" :path="path" :dur="packet.travel + 'ms'" calcMode="linear"
          :keyPoints="packet.reverse ? '1;0' : '0;1'" keyTimes="0;1" rotate="auto" fill="freeze" />
        <animate :ref="start" begin="indefinite" attributeName="opacity" values="0;1;1;0" keyTimes="0;.1;.88;1"
          :dur="packet.travel + 'ms'" fill="freeze" />
        <circle r="9" :fill="packet.visual.color" opacity=".28" />
        <rect v-if="packet.visual.mark === 'block'" x="-5" y="-5" width="10" height="10" rx="2" />
        <path v-else-if="packet.visual.mark === 'pow'" d="M-6-4 7 0-6 4Z" />
        <circle v-else-if="packet.visual.mark === 'io'" r="5" fill="#111718" :stroke="packet.visual.color" stroke-width="2.5" />
        <rect v-else x="-6" y="-3" width="12" height="6" rx="3" />
      </g>
    </template>
    <g v-else :transform="`translate(${geometry[1]}, ${geometry[2]}) rotate(${directionAngle})`">
      <circle r="8" :fill="activeColor" opacity=".22" />
      <path d="M-5-4 6 0-5 4-2.5 0Z" :fill="activeColor" />
    </g>
  </g>
</template>
