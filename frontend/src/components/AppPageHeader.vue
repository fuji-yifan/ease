<script setup lang="ts">
import AppIcon from "./AppIcon.vue";

withDefaults(
  defineProps<{
    title: string;
    subtitle?: string;
    back?: boolean;
    backLabel?: string;
  }>(),
  { subtitle: "", back: false, backLabel: "返回" },
);

defineEmits<{ back: [] }>();
</script>

<template>
  <div class="page-head">
    <div class="page-head__main">
      <button v-if="back" type="button" class="back-button" @click="$emit('back')">
        <span class="back-button__icon">
          <AppIcon name="chevron-left" :size="16" :stroke-width="2" />
        </span>
        {{ backLabel }}
      </button>
      <h1 class="page-title">{{ title }}</h1>
      <p v-if="subtitle" class="page-sub">{{ subtitle }}</p>
      <slot name="meta" />
    </div>
    <div v-if="$slots.actions" class="page-actions">
      <slot name="actions" />
    </div>
  </div>
</template>

<style scoped>
.back-button {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 12px;
  padding: 8px 0;
  border: 0;
  background: transparent;
  color: var(--ease-muted);
  font-family: var(--ease-font);
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
  transition: color 0.18s ease;
}

.back-button:hover {
  color: var(--ease-ink);
}

.back-button:focus-visible {
  outline: 2px solid var(--ease-line-strong);
  outline-offset: 4px;
  border-radius: var(--ease-radius-pill);
}

.back-button__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--ease-ink);
  color: var(--ease-surface);
  transition: transform 0.18s ease, background-color 0.18s ease;
}

.back-button:hover .back-button__icon {
  transform: translateX(-3px);
  background: var(--ease-accent);
}

@media (max-width: 639px) {
  .back-button {
    margin-bottom: 12px;
  }
}
</style>
