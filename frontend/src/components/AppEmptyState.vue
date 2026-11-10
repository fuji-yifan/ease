<script setup lang="ts">
import AppIcon from "./AppIcon.vue";

withDefaults(
  defineProps<{
    title: string;
    description?: string;
    icon?: string;
  }>(),
  { description: "", icon: "activity" },
);
</script>

<template>
  <div class="empty-state">
    <div class="empty-state__icon">
      <AppIcon :name="icon" :size="24" />
    </div>
    <p class="empty-state__title">{{ title }}</p>
    <p v-if="description" class="empty-state__desc">{{ description }}</p>
    <slot name="description" />
    <div v-if="$slots.actions" class="empty-state__actions">
      <slot name="actions" />
    </div>
  </div>
</template>

<style scoped>
.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 48px 24px;
  text-align: center;
}

.empty-state__icon {
  display: grid;
  place-items: center;
  width: 56px;
  height: 56px;
  border-radius: var(--ease-radius-lg);
  color: var(--ease-accent-ink);
  background: var(--ease-accent-soft);
  margin-bottom: 8px;
}

.empty-state__title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: 0;
  color: var(--ease-ink);
}

.empty-state__desc {
  margin: 0;
  max-width: 560px;
  color: var(--ease-muted);
  font-size: 14px;
  line-height: 1.6;
}

.empty-state__actions {
  margin-top: 16px;
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: center;
}
</style>
