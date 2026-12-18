<script setup>
import { computed, ref, watch } from "vue";

const props = defineProps({
  isLab: Boolean,
  liveNodes: { type: Array, default: () => [] },
  reports: { type: Array, default: () => [] },
  labNodes: { type: Object, default: () => ({}) },
  detailsByIndex: { type: Object, default: () => ({}) },
  loadingIndex: { type: Number, default: null },
});
const emit = defineEmits(["load-node", "inspect-block"]);

const selectedOwner = ref("");
const selectedShardKey = ref("");
const query = ref("");
const onlyForks = ref(false);

const owners = computed(() => {
  if (props.isLab) {
    return Object.entries(props.labNodes || {}).map(([id, node]) => {
      const shards = ["A", "B"].map(letter => {
        const blocks = (node.blocks || []).filter(b => b.shard === letter);
        const canonical = blocks.filter(b => b.main).length;
        const segments = [...new Set(blocks.map(b => b.segment).filter(Boolean))];
        return {
          key: `${id}:${letter}`,
          label: `Шард ${id}${letter}`,
          endpoint: `${id}${letter}`,
          online: (node.online || []).includes(letter),
          blocks: blocks.length,
          canonical_blocks: canonical,
          fork_blocks: blocks.length - canonical,
          min_height: blocks.length ? Math.min(...blocks.map(b => b.h)) : null,
          max_height: blocks.length ? Math.max(...blocks.map(b => b.h)) : null,
          segments,
          pending: 0,
          writes: null,
          reads: null,
          sample_bytes: null,
          recent_blocks: [...blocks].reverse().map(b => ({
            height: b.h,
            hash: b.hash,
            prev_hash: b.prev,
            main: b.main,
            segment: b.segment,
            tx_count: Array.isArray(b.tx) ? b.tx.length : null,
            tx: b.tx,
            nonce: b.nonce,
            size: null,
            readable: (node.online || []).includes(letter),
          })),
        };
      });
      return {
        id,
        name: `Нода ${id.slice(1)} (${id})`,
        localIndex: null,
        policy: { range_size: 4, segment_size: 2, pool: shards.map(s => s.endpoint) },
        pending: [],
        shards,
      };
    });
  }

  const list = [];
  const localIds = new Set();
  for (const node of props.liveNodes || []) {
    localIds.add(node.address);
    const details = props.detailsByIndex[node.index];
    const rawShards = details?.shards || node.shards || [];
    const shards = rawShards.map((s, idx) => ({
      key: `${node.address}:${s.endpoint}`,
      label: rawShards.length > 1 ? `Шард ${node.index}${String.fromCharCode(65 + idx)}` : `Шард ${node.index}`,
      endpoint: s.endpoint,
      online: s.online ?? true,
      blocks: s.blocks ?? 0,
      canonical_blocks: s.canonical_blocks ?? s.blocks ?? 0,
      fork_blocks: s.fork_blocks ?? 0,
      min_height: s.min_height ?? null,
      max_height: s.max_height ?? null,
      segments: s.segments || [],
      pending: s.pending ?? 0,
      writes: s.writes ?? 0,
      reads: s.reads ?? 0,
      last_op: s.last_op ?? null,
      last_height: s.last_height ?? null,
      sample_bytes: s.sample_bytes ?? null,
      range_size: s.range_size ?? null,
      segment_size: s.segment_size ?? null,
      recent_blocks: s.recent_blocks || (node.blocks || [])
        .filter(b => !b.shard || b.shard === s.endpoint)
        .slice().reverse(),
    }));
    list.push({
      id: node.address,
      name: `${node.id} (локальная)`,
      localIndex: node.index,
      policy: details?.policy || (shards[0]?.range_size
        ? { range_size: shards[0].range_size, segment_size: shards[0].segment_size, pool: shards.map(s => s.endpoint) }
        : null),
      pending: details?.pending || [],
      shards,
    });
  }

  const aliases = new Map((props.liveNodes || []).filter(n => n.identity).map(n => [n.identity, n.address]));
  for (const report of props.reports || []) {
    if (!report.online || !report.shards?.length) continue;
    const resolved = aliases.get(report.id) || (report.address && aliases.get(report.address)) || report.address || `id:${report.id}`;
    if (localIds.has(resolved)) continue;
    const label = report.name || report.id;
    const shards = report.shards.map((s, idx) => ({
      key: `${resolved}:${s.endpoint}`,
      label: report.shards.length > 1 ? `Шард ${label} #${idx + 1}` : `Шард ${label}`,
      endpoint: s.endpoint,
      online: true,
      blocks: s.blocks ?? 0,
      canonical_blocks: s.canonical_blocks ?? s.blocks ?? 0,
      fork_blocks: s.fork_blocks ?? 0,
      min_height: s.min_height ?? null,
      max_height: s.max_height ?? null,
      segments: s.segments || [],
      pending: s.pending ?? 0,
      writes: s.writes ?? 0,
      reads: s.reads ?? 0,
      last_op: s.last_op ?? null,
      last_height: s.last_height ?? null,
      sample_bytes: null,
      range_size: s.range_size ?? null,
      segment_size: s.segment_size ?? null,
      recent_blocks: (report.blocks || [])
        .filter(b => !b.shard || b.shard === s.endpoint)
        .slice().reverse(),
    }));
    list.push({
      id: resolved,
      name: `${label} (телеметрия)`,
      localIndex: null,
      policy: shards[0]?.range_size
        ? { range_size: shards[0].range_size, segment_size: shards[0].segment_size, pool: shards.map(s => s.endpoint) }
        : null,
      pending: [],
      shards,
    });
  }
  return list;
});

const currentOwner = computed(() =>
  owners.value.find(item => item.id === selectedOwner.value) || owners.value[0] || null
);

watch(
  currentOwner,
  owner => {
    if (!owner) return;
    if (owner.localIndex != null && !props.detailsByIndex[owner.localIndex]) {
      emit("load-node", owner.localIndex);
    }
    if (!owner.shards.some(s => s.key === selectedShardKey.value)) {
      selectedShardKey.value = owner.shards[0]?.key || "";
    }
  },
  { immediate: true },
);

const currentShard = computed(() =>
  currentOwner.value?.shards.find(s => s.key === selectedShardKey.value) || currentOwner.value?.shards[0] || null
);

const visibleBlocks = computed(() => {
  const blocks = currentShard.value?.recent_blocks || [];
  const q = query.value.trim().toLowerCase();
  return blocks.filter(block => {
    if (onlyForks.value && block.main) return false;
    if (!q) return true;
    return String(block.height).includes(q)
      || (block.hash || "").toLowerCase().includes(q)
      || (block.segment || "").toLowerCase().includes(q);
  });
});

function formatBytes(bytes) {
  if (bytes == null) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

const shortHash = hash => hash ? `${hash.slice(0, 10)}…${hash.slice(-8)}` : "—";

function openBlock(block) {
  emit("inspect-block", {
    ...block,
    prev: block.prev_hash ?? block.prev ?? null,
    localIndex: currentOwner.value?.localIndex ?? null,
    nodes: currentOwner.value ? [currentOwner.value.name] : [],
    shards: currentShard.value ? [currentShard.value.endpoint] : [],
  });
}
</script>

<template>
  <section class="card shard-panel" aria-labelledby="shard-panel-title">
    <header class="card-heading chain-heading">
      <div class="card-title">
        <h2 id="shard-panel-title"><ui-icon name="database" /> Данные шардов</h2>
        <p>Распределение диапазонов высот, сегменты, очередь записи и сохранённые блоки на шардах</p>
      </div>
      <div class="toolbar chain-tools">
        <select v-if="owners.length" :value="currentOwner?.id || ''" aria-label="Нода для просмотра шардов"
          @change="selectedOwner = $event.target.value">
          <option v-for="owner in owners" :key="owner.id" :value="owner.id">{{ owner.name }}</option>
        </select>
        <button v-if="currentOwner?.localIndex != null" type="button" class="button"
          :disabled="loadingIndex === currentOwner.localIndex"
          @click="emit('load-node', currentOwner.localIndex)">
          <ui-icon name="refresh-cw" /> {{ loadingIndex === currentOwner.localIndex ? 'Читаем…' : 'Обновить шарды' }}
        </button>
      </div>
    </header>

    <div v-if="currentOwner" class="shard-body">
      <div v-if="currentOwner.policy || currentOwner.pending.length" class="shard-policy-bar">
        <span v-if="currentOwner.policy">Диапазон: <strong>{{ currentOwner.policy.range_size }}</strong></span>
        <span v-if="currentOwner.policy">Сегмент: <strong>{{ currentOwner.policy.segment_size }}</strong></span>
        <span v-if="currentOwner.policy">Шардов в пуле: <strong>{{ currentOwner.policy.pool.length }}</strong></span>
        <span :class="{ 'warn-text': currentOwner.pending.length > 0 }">
          Очередь записи (pending): <strong>{{ currentOwner.pending.length }}</strong>
        </span>
      </div>

      <div class="shard-cards">
        <button v-for="shard in currentOwner.shards" :key="shard.key" type="button"
          class="shard-card" :class="{ selected: shard.key === currentShard?.key, offline: !shard.online }"
          @click="selectedShardKey = shard.key">
          <div class="shard-card-head">
            <strong>{{ shard.label }}</strong>
            <span class="shard-state" :class="shard.online ? 'online' : 'offline'">
              {{ shard.online ? 'Онлайн' : 'Офлайн' }}
            </span>
          </div>
          <code class="shard-endpoint">{{ shard.endpoint }}</code>
          <div class="shard-metrics">
            <span>Блоков: <b>{{ shard.blocks }}</b></span>
            <span>Основных: <b>{{ shard.canonical_blocks }}</b></span>
            <span :class="{ 'warn-text': shard.fork_blocks > 0 }">Форков: <b>{{ shard.fork_blocks }}</b></span>
            <span v-if="shard.min_height != null">Высоты: <b>#{{ shard.min_height }}–#{{ shard.max_height }}</b></span>
            <span v-if="shard.writes != null">I/O: <b>W:{{ shard.writes }} R:{{ shard.reads }}</b></span>
            <span v-if="shard.sample_bytes != null">Выборка: <b>{{ formatBytes(shard.sample_bytes) }}</b></span>
          </div>
          <div v-if="shard.segments.length" class="shard-segments">
            <span v-for="seg in shard.segments" :key="seg" class="seg-chip">{{ seg }}</span>
          </div>
        </button>
      </div>

      <div v-if="currentShard" class="shard-blocks-section">
        <div class="toolbar shard-blocks-toolbar">
          <h3>Блоки на {{ currentShard.label }} ({{ visibleBlocks.length }})</h3>
          <input v-model="query" aria-label="Фильтр блоков шарда" placeholder="Высота, сегмент или хеш">
          <button v-if="currentShard.fork_blocks > 0" type="button" class="button"
            :class="{ primary: onlyForks }" @click="onlyForks = !onlyForks">
            {{ onlyForks ? 'Все блоки' : 'Только форки' }}
          </button>
        </div>

        <div v-if="visibleBlocks.length" class="audit-table-wrap shard-table-wrap">
          <table class="audit-table">
            <thead>
              <tr>
                <th>Высота</th>
                <th>Сегмент</th>
                <th>Ветвь</th>
                <th>Хеш блока</th>
                <th>Транзакции</th>
                <th>Размер</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="block in visibleBlocks" :key="block.hash">
                <th scope="row">#{{ block.height }}</th>
                <td>{{ block.segment || '—' }}</td>
                <td>
                  <span class="chain-badge" :class="block.main ? 'main' : 'fork'">
                    {{ block.main ? 'Основная' : 'Форк' }}
                  </span>
                </td>
                <td><code :title="block.hash">{{ shortHash(block.hash) }}</code></td>
                <td>{{ block.tx_count ?? '—' }}</td>
                <td>{{ formatBytes(block.size) }}</td>
                <td>
                  <button type="button" class="text-button" @click="openBlock(block)">Открыть</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted small shard-empty-note">Нет блоков по текущему фильтру.</p>
      </div>
    </div>

    <div v-else class="journal-empty">
      <ui-icon name="database" />
      <span>Нет активных шардов — запустите локальные ноды или тестовый сценарий.</span>
    </div>
  </section>
</template>
