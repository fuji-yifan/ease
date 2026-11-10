<script setup lang="ts">
import AppBreadcrumbs from "./AppBreadcrumbs.vue";
import AppIcon from "./AppIcon.vue";
import { useTheme } from "../composables/useTheme";

defineEmits<{ toggle: [] }>();

const { theme, toggleTheme } = useTheme();
</script>

<template>
  <VaNavbar class="ease-navbar">
    <template #left>
      <VaButton
        preset="plain"
        size="small"
        class="nav-icon-btn"
        aria-label="切换侧边栏"
        @click="$emit('toggle')"
      >
        <AppIcon name="menu" :size="20" />
      </VaButton>
      <span class="nav-divider" aria-hidden="true" />
      <AppBreadcrumbs />
    </template>
    <template #right>
      <VaButton
        preset="plain"
        size="small"
        class="nav-icon-btn"
        :aria-label="theme === 'dark' ? '切换到浅色主题' : '切换到深色主题'"
        @click="toggleTheme"
      >
        <AppIcon :name="theme === 'dark' ? 'sun' : 'moon'" :size="18" />
      </VaButton>
    </template>
  </VaNavbar>
</template>
