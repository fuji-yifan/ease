<script setup lang="ts">
import { onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import { errorMessage, listExperience } from "../api";
import { useEaseStore } from "../stores/ease";
import type { ExperienceItem } from "../types";

const props = defineProps<{ id: string }>();
const router = useRouter();
const toast = useAppToast();
const store = useEaseStore();

const items = ref<ExperienceItem[]>([]);
const query = ref("");
const loading = ref(true);

const columns = [
  { key: "category", label: "类别", width: 110 },
  { key: "title", label: "标题" },
  { key: "lesson", label: "经验教训" },
  { key: "similarity", label: "相似度", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "created_at", label: "沉淀时间", width: 190 },
];

onMounted(load);

async function load() {
  loading.value = true;
  try {
    items.value = await listExperience(props.id, query.value.trim());
    store.rememberProject(props.id);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    loading.value = false;
  }
}

function categoryLabel(category: string): string {
  const map: Record<string, string> = {
    prompt: "提示词",
    safety: "安全",
    tool_use: "工具调用",
    efficiency: "效率",
    observability: "可观测性",
    capability: "能力接入",
  };
  return map[category] ?? category;
}
</script>

<template>
  <AppPageHeader
    title="经验库"
    subtitle="影子验证通过或被导出的候选会沉淀为经验；后续候选会检索相关经验，用于 RAG 消融对比。"
    back
    back-label="返回项目"
    @back="router.push(`/projects/${props.id}`)"
  >
    <template #actions>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="loading" @click="load">
        <AppIcon name="refresh" :size="16" />
        刷新
      </VaButton>
    </template>
  </AppPageHeader>

  <div class="panel">
    <div class="search-row">
      <VaInput
        v-model="query"
        placeholder="按标题或教训检索经验"
        clearable
        @keyup.enter="load"
        @clear="load"
      />
      <VaButton class="ease-btn-primary" @click="load">
        <AppIcon name="search" :size="16" />
        检索
      </VaButton>
    </div>

    <div class="table-wrap">
      <VaDataTable
        class="ease-table"
        :items="items"
        :columns="columns"
        :loading="loading"
        hoverable
      >
        <template #cell(category)="{ rowData }">
          <StatusChip :label="categoryLabel(rowData.category)" tone="info" />
        </template>
        <template #cell(title)="{ rowData }">
          <span class="cell-strong">{{ rowData.title }}</span>
        </template>
        <template #cell(lesson)="{ rowData }">
          <span class="cell-muted">{{ rowData.lesson }}</span>
        </template>
        <template #cell(similarity)="{ rowData }">
          {{ rowData.similarity ?? "—" }}
        </template>
        <template #cell(created_at)="{ rowData }">
          <span class="mono muted">{{ rowData.created_at }}</span>
        </template>
        <template #no-data>
          <AppEmptyState
            icon="experience"
            title="还没有沉淀经验"
            description="先跑一次评测，并对候选执行影子验证或导出。"
          />
        </template>
      </VaDataTable>
    </div>
  </div>
</template>

<style scoped>
.search-row {
  display: flex;
  gap: 12px;
  margin-bottom: 16px;
}

.search-row > *:first-child {
  flex: 1;
}

.cell-strong {
  font-weight: 500;
}

.cell-muted {
  color: var(--ease-muted);
}

@media (max-width: 639px) {
  .search-row {
    flex-direction: column;
  }
}
</style>
