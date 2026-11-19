<script setup lang="ts">
import AppEmptyState from "./AppEmptyState.vue";

withDefaults(
  defineProps<{
    message: string;
    title?: string;
    loading?: boolean;
  }>(),
  { title: "加载失败", loading: false },
);

defineEmits<{ retry: [] }>();
</script>

<template>
  <AppEmptyState icon="alert" :title="title" :description="message">
    <template #actions>
      <VaButton class="ease-btn-primary" :loading="loading" @click="$emit('retry')">重新加载</VaButton>
    </template>
  </AppEmptyState>
</template>
