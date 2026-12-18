<script setup>
import { computed, ref } from "vue";

const props = defineProps({ nodes: { type: Object, required: true } });
const selected = ref("");
const query = ref("");
const owner = computed(() => Object.hasOwn(props.nodes, selected.value) ? selected.value : Object.keys(props.nodes)[0]);
const node = computed(() => props.nodes[owner.value]);
const matches = computed(() => {
  const match = query.value.trim().toLowerCase();
  return Object.entries(node.value?.tx || {})
    .filter(([name, tx]) => name.toLowerCase().includes(match) || tx.id.includes(match))
    .map(([name, tx]) => ({
      name, ...tx,
      blocks: node.value.blocks.filter(block => block.main && block.tx.includes(tx.id)),
    }));
});
const emission = computed(() => node.value.genesis + node.value.rewards);
const statuses = {
  FINALIZED: "Финализирована", CONFIRMED: "Подтверждена", PENDING: "В мемпуле",
  REJECTED: "Отклонена", NOT_FOUND: "Не найдена",
};
</script>

<template>
  <div v-if="node" class="chain-audit">
    <h3>Вершины нод</h3>
    <div class="audit-table-wrap">
      <table class="audit-table">
        <thead><tr><th>Нода</th><th>Высота</th><th>Хеш вершины</th></tr></thead>
        <tbody>
          <tr v-for="(row, id) in nodes" :key="id" :class="{ 'selected-row': id === owner }">
            <th scope="row">{{ id }}</th><td>{{ row.height }}</td><td><code>{{ row.hash }}</code></td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="toolbar audit-toolbar">
      <select v-model="selected" aria-label="Нода для сверки">
        <option value="" disabled>Нода {{ owner }}</option>
        <option v-for="id in Object.keys(nodes)" :key="id" :value="id">{{ id }}</option>
      </select>
      <input v-model="query" aria-label="Поиск транзакции" placeholder="Метка или TxID">
    </div>

    <h3>Транзакции {{ owner }}</h3>
    <p v-if="!matches.length" class="muted small">Нет подходящих транзакций.</p>
    <div v-else class="audit-table-wrap">
      <table class="audit-table">
        <thead><tr><th>Перевод</th><th>Статус</th><th>Подтв.</th><th>Вхождения</th><th>Блоки основной цепочки</th></tr></thead>
        <tbody>
          <tr v-for="tx in matches" :key="tx.name">
            <th scope="row">{{ tx.name }}</th><td>{{ statuses[tx.status] || tx.status }}</td><td>{{ tx.count }}</td>
            <td>{{ tx.hits.length }}</td>
            <td><code>{{ tx.id }}</code>
              <div v-for="block in tx.blocks" :key="block.hash">#{{ block.h }} <code>{{ block.hash }}</code></div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <h3>Эмиссия на вершине #{{ node.height }}</h3>
    <dl class="facts audit-emission">
      <dt>Genesis</dt><dd>{{ node.genesis }}</dd>
      <dt>Coinbase</dt><dd>{{ node.rewards }}</dd>
      <dt>Ожидаемая сумма</dt><dd>{{ emission }}</dd>
      <dt>Фактические UTXO</dt>
      <dd>{{ node.total }} · <span :class="emission === node.total ? 'pass' : 'warn'">{{ emission === node.total ? 'Совпадает' : 'Расхождение' }}</span></dd>
    </dl>
    <details>
      <summary>Блоки на шардах {{ owner }}</summary>
      <div class="audit-table-wrap">
        <table class="audit-table">
          <thead><tr><th>Шард</th><th>Сегмент</th><th>Высота</th><th>Ветвь</th><th>Хеш блока</th></tr></thead>
          <tbody>
            <tr v-for="block in node.blocks" :key="block.shard + block.hash">
              <th scope="row">{{ owner }}{{ block.shard }}</th><td>{{ block.segment }}</td><td>{{ block.h }}</td>
              <td>{{ block.main ? 'Основная' : 'Боковая' }}</td><td><code>{{ block.hash }}</code></td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>
    <details>
      <summary>UTXO и балансы {{ owner }}</summary>
      <dl class="facts audit-emission">
        <template v-for="(balance, account) in node.balances" :key="account">
          <dt>{{ account }}</dt><dd>{{ balance }}</dd>
        </template>
      </dl>
      <pre>{{ JSON.stringify(node.outputs, null, 2) }}</pre>
    </details>
  </div>
  <p v-else class="muted">Ожидаем снимок цепочки.</p>
</template>
