<script setup>
defineProps({ run: { type: Object, required: true } });

const icons = { done: "check", active: "activity", waiting: "minus", failed: "circle-alert" };
const labels = { done: "завершён", active: "выполняется", waiting: "ожидает", failed: "ошибка" };
</script>

<template>
  <section class="graph-run" aria-label="Ход сценария">
    <div class="graph-run-heading">
      <strong>{{ run.title }}</strong>
      <span class="graph-run-status" :class="run.status" role="status">{{ run.statusLabel }}</span>
    </div>
    <ol v-if="run.steps?.length" class="graph-run-steps">
      <li v-for="step in run.steps" :key="step.id" :class="step.status" :aria-current="step.status === 'active' ? 'step' : undefined"
        :aria-label="step.label + ', ' + labels[step.status]">
        <ui-icon :name="icons[step.status]" /> <span>{{ step.label }}</span>
      </li>
    </ol>
    <p v-if="run.message" class="graph-run-message">{{ run.message }}</p>
  </section>
</template>
