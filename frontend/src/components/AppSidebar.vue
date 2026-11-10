<script setup lang="ts">
import { computed } from "vue";
import { storeToRefs } from "pinia";
import { RouterLink, useRoute } from "vue-router";

import AppIcon from "./AppIcon.vue";
import { buildNavGroups } from "../navigation";
import { useEaseStore } from "../stores/ease";

defineProps<{
  collapsed: boolean;
  mobileOpen: boolean;
}>();

defineEmits<{ navigate: [] }>();

const route = useRoute();
const store = useEaseStore();
const { lastProjectId } = storeToRefs(store);

const groups = computed(() => {
  const id = lastProjectId.value;
  return buildNavGroups(id ? `/projects/${id}/experience` : undefined);
});

const activeKey = computed(() => (route.meta.nav as string | undefined) ?? "projects");
</script>

<template>
  <div v-if="mobileOpen" class="ease-sidebar-backdrop" @click="$emit('navigate')" />
  <aside class="ease-sidebar" :class="{ collapsed, 'mobile-open': mobileOpen }">
    <RouterLink to="/projects" class="ease-sidebar__brand" @click="$emit('navigate')">
      <span class="brand-mark">E</span>
      <span class="brand-text">
        <strong>EASE</strong>
        <small>评测驱动的智能体自进化</small>
      </span>
    </RouterLink>

    <nav class="ease-sidebar__nav">
      <div v-for="group in groups" :key="group.title" class="ease-nav-group">
        <p class="ease-nav-group__title">{{ group.title }}</p>
        <RouterLink
          v-for="item in group.items"
          :key="item.key"
          :to="item.to"
          class="ease-nav-item"
          :class="{ active: activeKey === item.key }"
          :title="item.label"
          :aria-label="item.label"
          @click="$emit('navigate')"
        >
          <span class="ease-nav-item__icon">
            <AppIcon :name="item.icon" :size="18" />
          </span>
          <span class="ease-nav-item__label">{{ item.label }}</span>
        </RouterLink>
      </div>
    </nav>

    <div class="ease-sidebar__foot" :title="collapsed ? '默认只读' : undefined">
      <span class="ease-sidebar__foot-dot" />
      <span class="ease-sidebar__foot-label">默认只读 · 验证后可写回</span>
    </div>
  </aside>
</template>
