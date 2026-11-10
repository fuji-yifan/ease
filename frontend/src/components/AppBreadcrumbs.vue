<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, useRoute } from "vue-router";

import AppIcon from "./AppIcon.vue";

interface Crumb {
  label: string;
  to?: string;
}

const route = useRoute();

const crumbs = computed<Crumb[]>(() => {
  const id = String(route.params.id ?? "");
  switch (route.name) {
    case "projects":
      return [{ label: "项目" }];
    case "project":
      return [{ label: "项目", to: "/projects" }, { label: "项目详情" }];
    case "experience":
      return [
        { label: "项目", to: "/projects" },
        { label: "项目详情", to: `/projects/${id}` },
        { label: "经验库" },
      ];
    case "changes":
      return [
        { label: "项目", to: "/projects" },
        { label: "项目详情", to: `/projects/${id}` },
        { label: "变更记录" },
      ];
    case "tasksets":
      return [{ label: "任务集" }];
    case "run":
      return [{ label: "项目", to: "/projects" }, { label: "评测运行" }];
    case "suggestions":
      return [
        { label: "项目", to: "/projects" },
        { label: "评测运行", to: `/runs/${id}` },
        { label: "建议中心" },
      ];
    default:
      return [{ label: "项目", to: "/projects" }];
  }
});
</script>

<template>
  <nav class="ease-crumbs" aria-label="面包屑">
    <template v-for="(crumb, index) in crumbs" :key="`${crumb.label}-${index}`">
      <RouterLink
        v-if="crumb.to && index < crumbs.length - 1"
        :to="crumb.to"
        class="ease-crumbs__link"
      >
        {{ crumb.label }}
      </RouterLink>
      <span v-else class="ease-crumbs__current">{{ crumb.label }}</span>
      <AppIcon
        v-if="index < crumbs.length - 1"
        name="chevron-right"
        :size="13"
        class="ease-crumbs__sep"
      />
    </template>
  </nav>
</template>
