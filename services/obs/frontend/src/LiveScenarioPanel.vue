<script setup>
import { computed, ref, watch } from "vue";

const props = defineProps({
  state: { type: Object, required: true },
  available: Boolean,
  pending: Boolean,
  lastTx: String,
  wallet: String,
  walletReady: Boolean,
});
const emit = defineEmits(["start", "stop", "results"]);

const selected = ref(props.state.case || "1");
const tx = ref("");
const running = computed(() => props.state.status === "running");
const catalog = computed(() => props.state.catalog || []);
const e2eCatalog = computed(() => catalog.value.filter(item => item.group === "e2e"));
const integrationCatalog = computed(() => catalog.value.filter(item => item.group === "integration"));
const demoCatalog = computed(() => catalog.value.filter(item => item.group === "demo"));
const scenario = computed(() => catalog.value.find(item => item.id === selected.value) || catalog.value[0]);
const failure = computed(() => props.state.results?.find(row => row.status === "failed")?.message || props.state.message);
const statuses = {
  ready: "Готов к запуску", running: "Выполняется", passed: "Проверки пройдены",
  inconclusive: "Недостаточно наблюдений", failed: "Обнаружена ошибка", stopped: "Остановлен",
};
const validTx = computed(() => !tx.value.trim() || /^[a-f0-9]{64}$/i.test(tx.value.trim()));
watch(() => props.state.case, next => {
  if (next && running.value) selected.value = next;
}, { immediate: true });
</script>

<template>
  <section class="live-scenarios" aria-labelledby="live-scenarios-title">
    <h3 id="live-scenarios-title">Сценарии тест-плана</h3>
    <template v-if="scenario">
      <select v-model="selected" class="full" aria-label="Сценарий реального блокчейна" :disabled="running || pending">
        <optgroup v-if="e2eCatalog.length" label="Сквозные">
          <option v-for="item in e2eCatalog" :key="item.id" :value="item.id">{{ item.title }}</option>
        </optgroup>
        <optgroup v-if="integrationCatalog.length" label="Интеграционные">
          <option v-for="item in integrationCatalog" :key="item.id" :value="item.id">{{ item.title }}</option>
        </optgroup>
        <optgroup v-if="demoCatalog.length" label="Интерактивный показ">
          <option v-for="item in demoCatalog" :key="item.id" :value="item.id">{{ item.title }}</option>
        </optgroup>
      </select>
      <p class="muted small">{{ scenario.description }}</p>
      <p v-if="scenario.requires_confirmation && !wallet" class="muted small">Для показа настройте тестовый кошелёк на сервере.</p>
      <p v-else-if="scenario.requires_confirmation && available && !walletReady" class="muted small">Ждём синхронизированного пира.</p>
      <label v-if="scenario.uses_tx" class="field-label live-tx">
        TxID
        <input v-model="tx" class="full" :placeholder="lastTx ? 'Последний тестовый перевод' : '64 hex-символа'"
          maxlength="64" spellcheck="false" :aria-invalid="!validTx" :disabled="running || pending">
      </label>
      <p v-if="scenario.uses_tx && !validTx" class="warn small">Введите 64 шестнадцатеричных символа.</p>
      <div v-if="state.case" class="run-status" :class="state.status" role="status">
        <i></i>{{ statuses[state.status] }}
      </div>
      <p v-if="state.status === 'failed' && failure" class="scenario-error" role="alert">{{ failure }}</p>
      <div class="toolbar">
        <button v-if="running" type="button" class="button grow" :disabled="pending || state.broadcasting" @click="emit('stop')">
          <ui-icon name="square" /> Остановить
        </button>
        <button v-else type="button" class="button primary grow"
          :disabled="!available || pending || (scenario.uses_tx && !validTx) || (scenario.requires_confirmation && (!wallet || !walletReady))"
          @click="emit('start', { case: selected, tx: scenario.uses_tx ? tx.trim().toLowerCase() || null : null })">
          <ui-icon name="play" /> {{ scenario.requires_confirmation ? 'Подготовить показ' : 'Запустить проверку' }}
        </button>
        <button v-if="state.results?.length" type="button" class="button" @click="emit('results')">Результаты</button>
      </div>
    </template>
    <p v-else class="muted small">Загружаем сценарии…</p>
  </section>
</template>
