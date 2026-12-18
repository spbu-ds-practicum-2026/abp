<script setup>
import { computed, nextTick, ref, watch } from "vue";
import { buildChainTree } from "./network.js";

const props = defineProps({
  sources: { type: Array, default: () => [] },
  isLab: Boolean,
});
const emit = defineEmits(["inspect-block"]);

const selectedNode = ref("all");
const forksOnly = ref(false);
const viewport = ref(null);
const stickToEnd = ref(true);

const availableSources = computed(() => props.sources.filter(src => src.tip || (src.blocks || []).length > 0));
watch(availableSources, list => {
  if (selectedNode.value !== "all" && !list.some(item => item.id === selectedNode.value)) {
    selectedNode.value = "all";
  }
});

const tree = computed(() => buildChainTree(availableSources.value, selectedNode.value, forksOnly.value));
const shortHash = hash => hash ? `${hash.slice(0, 8)}…${hash.slice(-6)}` : "";
const shortShard = value => {
  if (!value) return "";
  if (value.length <= 16) return value;
  return value.replace(/^127\.0\.0\.1:/, ":");
};

function onScroll() {
  const el = viewport.value;
  if (!el) return;
  stickToEnd.value = el.scrollWidth - el.clientWidth - el.scrollLeft < 48;
}

watch(
  () => [tree.value.width, tree.value.stats.total, selectedNode.value],
  async () => {
    if (!stickToEnd.value) return;
    await nextTick();
    const el = viewport.value;
    if (el) el.scrollLeft = el.scrollWidth;
  },
  { flush: "post" },
);
</script>

<template>
  <section class="card chain-panel" aria-labelledby="chain-tree-title">
    <header class="card-heading chain-heading">
      <div class="card-title">
        <h2 id="chain-tree-title"><ui-icon name="git-branch" /> Цепочки блокчейна и форки</h2>
        <p>{{ isLab ? 'Все блоки стенда: основная ветвь и боковые форки по высотам' : 'Цепочки по отчётам нод; если блоки не переданы, показана только вершина' }}</p>
      </div>
      <div class="toolbar chain-tools">
        <span class="chain-pill">Блоков: <strong>{{ tree.stats.total }}</strong></span>
        <span class="chain-pill" :class="{ 'has-fork': tree.stats.forks > 0 }">
          Форки: <strong>{{ tree.stats.forks }}</strong>
        </span>
        <span v-if="tree.stats.competingTips > 1" class="chain-pill has-fork">
          Расхождение вершин: <strong>{{ tree.stats.competingTips }}</strong>
        </span>
        <select v-model="selectedNode" aria-label="Нода для отображения цепочки">
          <option value="all">Все ноды (общее дерево)</option>
          <option v-for="src in availableSources" :key="src.id" :value="src.id">
            {{ src.name }} (#{{ src.height }})
          </option>
        </select>
        <button v-if="tree.stats.forks > 0" type="button" class="button"
          :class="{ primary: forksOnly }" @click="forksOnly = !forksOnly">
          {{ forksOnly ? 'Показать все блоки' : 'Только форки' }}
        </button>
      </div>
    </header>

    <div v-if="tree.nodes.length" ref="viewport" class="chain-viewport" @scroll="onScroll">
      <div class="chain-canvas" :style="{ width: tree.width + 'px', height: tree.height + 'px' }">
        <div v-for="col in tree.columns" :key="col.height" class="chain-col-header"
          :class="{ 'is-fork-col': col.hasFork }"
          :style="{ left: col.x + 'px', width: col.width + 'px' }">
          #{{ col.height }}
        </div>

        <svg class="chain-svg" :width="tree.width" :height="tree.height" aria-hidden="true">
          <path v-for="edge in tree.edges" :key="edge.id" :d="edge.path"
            class="chain-edge" :class="{ 'is-fork': edge.fork }" />
        </svg>

        <button v-for="node in tree.nodes" :key="node.hash" type="button"
          class="chain-block" :class="{ 'is-main': node.main, 'is-fork': !node.main, 'is-tip': node.tips.length > 0 }"
          :style="{ left: node.x + 'px', top: node.y + 'px', width: node.width + 'px', height: node.heightPx + 'px' }"
          @click="emit('inspect-block', node)">
          <span class="chain-block-top">
            <strong>#{{ node.height }}</strong>
            <span class="chain-badge" :class="node.main ? 'main' : 'fork'">
              {{ node.main ? 'Основная' : 'Форк' }}
            </span>
          </span>
          <code class="chain-hash" :title="node.hash">{{ shortHash(node.hash) }}</code>
          <span class="chain-block-meta">
            <span v-if="node.txCount != null">tx: {{ node.txCount }}</span>
            <span v-if="node.shards.length">{{ shortShard(node.shards[0]) }}</span>
            <span v-else-if="node.segment">{{ node.segment }}</span>
          </span>
          <span v-if="node.tips.length" class="chain-tips" :title="'Вершина: ' + node.tips.join(', ')">
            <span v-for="tipName in node.tips.slice(0, 2)" :key="tipName" class="tip-tag">{{ tipName }}</span>
            <span v-if="node.tips.length > 2" class="tip-tag">+{{ node.tips.length - 2 }}</span>
          </span>
        </button>
      </div>
    </div>

    <div v-else class="journal-empty">
      <ui-icon name="git-branch" />
      <span>Нет данных о блоках цепочки — запустите локальные ноды или сценарий.</span>
    </div>

    <div v-if="availableSources.length" class="chain-sources" aria-label="Вершины нод">
      <span v-for="src in availableSources" :key="src.id" class="tip-tag" :title="src.id + ': ' + (src.tip || 'вершина неизвестна')">
        {{ src.name }}: {{ src.tip ? '#' + src.height : 'вершина неизвестна' }}
      </span>
    </div>

    <footer class="chain-footer">
      <div class="legend">
        <span style="--role: #77e3b2"><i></i>Основная ветвь</span>
        <span style="--role: #f4a48f"><i></i>Боковая ветвь / форк</span>
        <span style="--role: #8bb3ff"><i></i>Текущая вершина ноды</span>
      </div>
      <span class="muted small">Нажмите на блок для просмотра заголовка, родителя и транзакций</span>
    </footer>
  </section>
</template>
