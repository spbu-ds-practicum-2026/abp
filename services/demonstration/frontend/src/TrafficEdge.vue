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
const started = new WeakSet();
function start(animation) {
  if (!animation?.beginElement || started.has(animation)) return;
  animation.beginElement();
  started.add(animation);
}
</script>

<template>
  <BaseEdge :id="id" :path="path" :interaction-width="0" :style="style" />
  <g v-if="data.packets.length" aria-hidden="true" class="traffic-overlay">
    <path :d="path" fill="none" :stroke="data.packets.at(-1).visual.color" class="traffic-route" />
    <g v-if="data.showLabel" :transform="`translate(${geometry[1]}, ${geometry[2] - 10})`">
      <rect :x="-(data.packets.at(-1).title.length * 3.8 + 8)" y="-15"
        :width="data.packets.at(-1).title.length * 7.6 + 16" height="22" rx="5" class="traffic-label-bg" />
      <text text-anchor="middle" class="traffic-label">{{ data.packets.at(-1).title }}</text>
    </g>
    <template v-if="data.motion">
      <g v-for="packet in data.packets" :key="packet.id" class="traffic-packet"
        :data-packet="packet.visual.mark" :fill="packet.visual.color">
        <animateMotion :ref="start" begin="indefinite" :path="path" :dur="packet.travel + 'ms'" calcMode="linear"
          :keyPoints="packet.reverse ? '1;0' : '0;1'" keyTimes="0;1" rotate="auto" fill="freeze" />
        <animate :ref="start" begin="indefinite" attributeName="opacity" values="0;1;1;0" keyTimes="0;.13;.85;1"
          :dur="packet.travel + 'ms'" fill="freeze" />
        <rect v-if="packet.visual.mark === 'block'" x="-4" y="-4" width="8" height="8" rx="1" />
        <path v-else-if="packet.visual.mark === 'pow'" d="M-5-3 5 0-5 3Z" />
        <circle v-else-if="packet.visual.mark === 'io'" r="4" fill="none" :stroke="packet.visual.color" stroke-width="2" />
        <rect v-else x="-5" y="-2.5" width="10" height="5" rx="2.5" />
      </g>
    </template>
    <circle v-else :cx="data.packets.at(-1).reverse ? sourceX : targetX"
      :cy="data.packets.at(-1).reverse ? sourceY : targetY" r="3" :fill="data.packets.at(-1).visual.color" />
  </g>
</template>
