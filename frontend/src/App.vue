<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterView, useRoute } from "vue-router";
import { useBreakpoint } from "vuestic-ui";

import AppNavbar from "./components/AppNavbar.vue";
import AppSidebar from "./components/AppSidebar.vue";
import { useTheme } from "./composables/useTheme";
import { readPref, writePref } from "./utils/storage";

const COLLAPSE_KEY = "ease.sidebarCollapsed";
const LEGACY_COLLAPSE_KEY = "agentclinic.sidebarCollapsed";

const route = useRoute();
const breakpoint = useBreakpoint();
const { initTheme } = useTheme();

// useBreakpoint returns a reactive proxy, so keep the lookup inside a computed;
// destructuring it in setup would freeze the value the component mounted with.
const mdDown = computed(() => breakpoint.mdDown);

// The icon rail is the default shape; users who explicitly expanded still get labels.
const desktopCollapsed = ref(readPref(COLLAPSE_KEY, LEGACY_COLLAPSE_KEY) !== "0");
const mobileOpen = ref(false);

const collapsed = computed(() => !mdDown.value && desktopCollapsed.value);

function toggleSidebar() {
  if (mdDown.value) {
    mobileOpen.value = !mobileOpen.value;
    return;
  }
  desktopCollapsed.value = !desktopCollapsed.value;
  writePref(COLLAPSE_KEY, desktopCollapsed.value ? "1" : "0");
}

watch(
  () => route.fullPath,
  () => {
    mobileOpen.value = false;
  },
);

watch(mdDown, (isDown) => {
  if (!isDown) mobileOpen.value = false;
});

onMounted(initTheme);
</script>

<template>
  <div class="ease-shell">
    <header class="ease-navbar-wrap">
      <AppNavbar @toggle="toggleSidebar" />
    </header>
    <div class="ease-body">
      <AppSidebar :collapsed="collapsed" :mobile-open="mobileOpen" @navigate="mobileOpen = false" />
      <div class="ease-content">
        <main class="ease-main">
          <RouterView />
        </main>
        <footer class="ease-footer">
          评测诊断：默认只读；只有验证通过的候选才会在显式确认后写回，并保留 EASE 快照可回退。
        </footer>
      </div>
    </div>
  </div>
</template>
