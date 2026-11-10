<script setup lang="ts">
withDefaults(
  defineProps<{
    label: string;
    tone?: "primary" | "success" | "warning" | "danger" | "info" | "secondary";
  }>(),
  { tone: "info" },
);
</script>

<template>
  <span class="status-chip" :class="`status-chip--${tone}`">{{ label }}</span>
</template>

<style scoped>
.status-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border-radius: var(--ease-radius-pill);
  background: var(--ease-surface-alt);
  color: var(--ease-muted);
  font-size: 12px;
  font-weight: 500;
  line-height: 18px;
  white-space: nowrap;
  vertical-align: middle;
}

.status-chip::before {
  content: "";
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.9;
}

.status-chip--primary {
  background: var(--ease-accent-soft);
  color: var(--ease-accent-ink);
}

.status-chip--success {
  background: var(--ease-success-soft);
  color: var(--ease-success-ink);
}

.status-chip--warning {
  background: var(--ease-warning-soft);
  color: var(--ease-warning-ink);
}

.status-chip--danger {
  background: var(--ease-danger-soft);
  color: var(--ease-danger-ink);
}

.status-chip--info {
  background: var(--ease-info-soft);
  color: var(--ease-info-ink);
}

.status-chip--secondary {
  background: var(--ease-surface-alt);
  color: var(--ease-muted);
}
</style>
