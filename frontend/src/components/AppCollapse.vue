<script setup lang="ts">
import { ref } from "vue";

import AppIcon from "./AppIcon.vue";

withDefaults(
  defineProps<{
    title: string;
  }>(),
  {},
);

const open = ref(false);
</script>

<template>
  <VaCollapse v-model="open" :header="title" class="app-collapse">
    <template #expand-icon>
      <AppIcon name="chevron-down" :size="16" class="app-collapse__chevron" :class="{ open }" />
    </template>
    <slot />
  </VaCollapse>
</template>

<style scoped>
.app-collapse__chevron {
  transition: transform 0.18s ease;
}

.app-collapse__chevron.open {
  transform: rotate(180deg);
}
</style>
