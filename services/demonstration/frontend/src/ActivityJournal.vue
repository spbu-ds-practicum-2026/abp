<script setup>
import { animate } from "animejs";
import { nextTick, ref, watch } from "vue";

const props = defineProps({
  isLab: Boolean,
  eventCount: Number,
  visibleLog: { type: Array, required: true },
  filter: String,
});
defineEmits(["filter", "export", "inspect"]);

const list = ref(null);
const formatTime = new Intl.DateTimeFormat("ru", { timeStyle: "medium" });
const roleIcons = { node: "server", client: "wallet", miner: "zap", shard: "database" };
const motion = matchMedia("(prefers-reduced-motion: reduce)");
watch(() => props.visibleLog[0]?.id, async () => {
  if (motion.matches) return;
  await nextTick();
  const row = list.value?.firstElementChild;
  if (row) animate(row, { opacity: [.62, 1], duration: 260 });
});
</script>

<template>
<section class="card journal" aria-labelledby="journal-title">
  <header class="card-heading journal-heading">
    <div class="card-title"><h2 id="journal-title">Журнал событий <span class="event-count">{{ eventCount }}</span></h2>
      <p>{{ isLab ? 'Операции текущего прогона' : 'Сообщения от наблюдаемых компонентов' }}</p>
    </div>
    <div class="toolbar">
      <select :value="filter" @change="$emit('filter', $event.target.value)" aria-label="Фильтр событий">
        <option value="chain">Операции цепочки</option><option value="all">Все события</option><option value="p2p">P2P</option>
        <option value="client">Клиент</option><option value="miner">Майнинг</option>
        <option value="shard">Шарды</option><option value="warnings">Предупреждения</option>
      </select>
      <button type="button" class="button" :disabled="!eventCount" @click="$emit('export')"><ui-icon name="download"></ui-icon> JSON</button>
    </div>
  </header>
  <div v-if="!visibleLog.length" class="journal-empty"><ui-icon name="activity"></ui-icon>
    {{ filter === 'chain' ? 'Ожидание операций цепочки.' : eventCount ? 'Нет событий для выбранного фильтра.' : 'События появятся при обмене данными.' }}
  </div>
  <div v-else class="event-list" ref="list">
    <button v-for="event in visibleLog" :key="event.id" class="event-row" type="button"
      @click="$emit('inspect', event)">
      <time>{{ formatTime.format(event.at) }}</time>
      <span class="event-name" :class="event.tone" :style="{ '--signal-color': event.visual?.color }">
        <ui-icon :name="event.visual?.icon || roleIcons[event.type] || 'waypoints'"></ui-icon>{{ event.title }}
      </span>
      <span class="event-route">{{ event.route || 'Сценарий' }}</span>
      <span class="event-text">{{ event.text }}</span>
      <ui-icon name="chevron-right"></ui-icon>
    </button>
  </div>
</section>

</template>
