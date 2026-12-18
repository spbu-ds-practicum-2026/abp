<script setup>
import { animate } from "animejs";
import { computed, nextTick, ref, watch } from "vue";

const props = defineProps({
  isLab: Boolean,
  eventCount: Number,
  visibleLog: { type: Array, required: true },
  filter: String,
  activeStepIndex: { type: Number, default: -1 },
  canJump: Boolean,
});
defineEmits(["filter", "export", "inspect", "jump"]);

const list = ref(null);
const query = ref("");
const limit = ref(50);
const frozen = ref(null);
const unseen = computed(() => frozen.value ? props.visibleLog.filter(event => event.id > (frozen.value[0]?.id || 0)).length : 0);
const matches = computed(() => {
  const words = query.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const events = frozen.value || props.visibleLog;
  return words.length ? events.filter(event => {
    const text = [event.title, event.text, event.route, event.op].join(" ").toLocaleLowerCase();
    return words.every(word => text.includes(word));
  }) : events;
});
const displayed = computed(() => matches.value.slice(0, limit.value));
watch(query, () => { limit.value = 50; });
watch(() => props.filter, () => { limit.value = 50; frozen.value = null; });
function toggleFreeze() { frozen.value = frozen.value ? null : props.visibleLog.slice(); }
const formatTime = new Intl.DateTimeFormat("ru", { timeStyle: "medium" });
const roleIcons = { node: "server", client: "wallet", miner: "zap", shard: "database" };
const motion = matchMedia("(prefers-reduced-motion: reduce)");
watch(() => props.visibleLog[0]?.id, async () => {
  if (motion.matches || frozen.value) return;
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
    <div class="toolbar journal-tools">
      <input v-model="query" type="search" aria-label="Поиск по событиям" placeholder="Поиск событий">
      <select :value="filter" @change="$emit('filter', $event.target.value)" aria-label="Фильтр событий">
        <option value="chain">Операции цепочки</option><option value="all">Все события</option><option value="p2p">P2P</option>
        <option value="client">Клиент</option><option value="miner">Майнинг</option>
        <option value="shard">Шарды</option><option value="warnings">Предупреждения</option>
      </select>
      <button type="button" class="button" :aria-pressed="Boolean(frozen)" @click="toggleFreeze">
        <ui-icon :name="frozen ? 'play' : 'pause'"></ui-icon>{{ frozen ? `Обновить${unseen ? ` (+${unseen})` : ''}` : 'Зафиксировать' }}
      </button>
      <button type="button" class="button" :disabled="!eventCount" @click="$emit('export')"><ui-icon name="download"></ui-icon> JSON</button>
    </div>
  </header>
  <div v-if="!matches.length" class="journal-empty"><ui-icon name="activity"></ui-icon>
    {{ eventCount ? 'Нет событий для выбранного фильтра или поиска.' : 'События появятся при обмене данными.' }}
  </div>
  <template v-else>
  <div class="journal-summary">Показано {{ displayed.length }} из {{ matches.length }} · {{ frozen ? 'журнал зафиксирован' : 'новые события сверху' }}<span v-if="!isLab"> · хранится до 500 последних</span></div>
  <div class="event-list" ref="list">
    <div v-for="event in displayed" :key="event.id" class="event-row-wrap"
      :class="{ 'is-current-step': isLab && activeStepIndex >= 0 && event.stepIndex === activeStepIndex }">
      <button class="event-row" type="button" @click="$emit('inspect', event)">
        <time>{{ isLab && event.stepIndex != null ? '#' + (event.stepIndex + 1) : formatTime.format(event.at) }}</time>
        <span class="event-name" :class="event.tone" :style="{ '--signal-color': event.visual?.color }">
          <ui-icon :name="event.visual?.icon || roleIcons[event.type] || 'waypoints'"></ui-icon>{{ event.title }}
        </span>
        <span class="event-route">{{ event.route || 'Сценарий' }}</span>
        <span class="event-text">{{ event.text }}</span>
        <ui-icon name="chevron-right"></ui-icon>
      </button>
      <button v-if="canJump && event.stepIndex != null" type="button" class="step-jump-btn"
        :title="'Перейти к шагу ' + (event.stepIndex + 1)"
        :aria-label="'Перейти к шагу ' + (event.stepIndex + 1)"
        @click.stop="$emit('jump', event.stepIndex)">
        <ui-icon name="scan"></ui-icon>
      </button>
    </div>
  </div>
  <div v-if="displayed.length < matches.length" class="journal-more">
    <button type="button" class="button" @click="limit += 50">Показать ещё 50</button>
  </div>
  </template>
</section>

</template>
