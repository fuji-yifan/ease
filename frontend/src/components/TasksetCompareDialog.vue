<script setup lang="ts">
import { computed, ref, watch } from "vue";

import DiffBlock from "./DiffBlock.vue";
import StatusChip from "./StatusChip.vue";
import { compareTasksetVersions, errorMessage } from "../api";
import type { TaskDiffEntry, TasksetVersionCompare } from "../types";

type ChipTone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

const props = defineProps<{
  visible: boolean;
  projectId: string;
  tasksetName: string;
  fromId: string;
  toId: string;
}>();

const emit = defineEmits<{ (event: "update:visible", value: boolean): void }>();

const loading = ref(false);
const error = ref("");
const compare = ref<TasksetVersionCompare | null>(null);
const selectedId = ref("");
const statusFilter = ref<"all" | "added" | "removed" | "changed">("all");

const STATUS_LABELS: Record<string, string> = {
  added: "新增",
  removed: "删除",
  changed: "变更",
  unchanged: "未变",
};

function statusLabel(entry: TaskDiffEntry): string {
  return STATUS_LABELS[entry.status] ?? entry.status;
}

function statusTone(entry: TaskDiffEntry): ChipTone {
  if (entry.status === "added") return "success";
  if (entry.status === "removed") return "danger";
  if (entry.status === "changed") return "warning";
  return "secondary";
}

const changedEntries = computed(() => {
  const entries = compare.value?.tasks ?? [];
  const visible = entries.filter((entry) => entry.status !== "unchanged");
  if (statusFilter.value === "all") return visible;
  return visible.filter((entry) => entry.status === statusFilter.value);
});

const totalChanges = computed(() => {
  const summary = compare.value?.summary;
  if (!summary) return 0;
  return summary.added + summary.removed + summary.changed;
});

type StatusFilter = "all" | "added" | "removed" | "changed";

const filterOptions: { value: StatusFilter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "added", label: "新增" },
  { value: "removed", label: "删除" },
  { value: "changed", label: "变更" },
];

const selected = computed(
  () => compare.value?.tasks.find((entry) => entry.id === selectedId.value) ?? null,
);

async function load() {
  selectedId.value = "";
  statusFilter.value = "all";
  compare.value = null;
  error.value = "";
  if (!props.visible || !props.projectId || !props.tasksetName || !props.fromId || !props.toId) {
    return;
  }
  loading.value = true;
  try {
    const result = await compareTasksetVersions(props.projectId, props.tasksetName, {
      from: props.fromId,
      to: props.toId,
    });
    compare.value = result;
    const first = result.tasks.find((entry) => entry.status !== "unchanged");
    selectedId.value = first?.id ?? "";
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    loading.value = false;
  }
}

watch(
  () => [props.visible, props.projectId, props.tasksetName, props.fromId, props.toId],
  () => {
    if (props.visible) load();
  },
  { immediate: true },
);

function close() {
  emit("update:visible", false);
}
</script>

<template>
  <VaModal
    :model-value="visible"
    title="任务集版本对比"
    size="large"
    close-button
    hide-default-actions
    @update:model-value="emit('update:visible', $event)"
  >
    <VaInnerLoading :loading="loading">
      <VaAlert v-if="error" color="danger" border="left" :title="error" />
      <template v-else-if="compare">
        <div class="compare-head">
          <div class="compare-labels">
            <span class="mono">{{ compare.from.label }}</span>
            <span aria-hidden="true">→</span>
            <span class="mono">{{ compare.to.label }}</span>
          </div>
          <div class="compare-counts">
            <StatusChip :label="`新增 ${compare.summary.added}`" tone="success" />
            <StatusChip :label="`删除 ${compare.summary.removed}`" tone="danger" />
            <StatusChip :label="`变更 ${compare.summary.changed}`" tone="warning" />
            <StatusChip :label="`未变 ${compare.summary.unchanged}`" tone="secondary" />
          </div>
        </div>

        <VaAlert
          v-if="compare.duplicate_ids.length"
          color="warning"
          border="left"
          :title="`有重复任务 ID：${compare.duplicate_ids.join('、')}（按最后一次出现对比）`"
          class="block-gap"
        />

        <p v-if="!totalChanges" class="muted">两个版本内容相同。</p>

        <div v-else class="compare-body">
          <div class="compare-list">
            <div class="list-filters">
              <button
                v-for="option in filterOptions"
                :key="option.value"
                type="button"
                class="filter-btn"
                :class="{ 'filter-btn--active': statusFilter === option.value }"
                @click="statusFilter = option.value"
              >
                {{ option.label }}
              </button>
            </div>
            <button
              v-for="entry in changedEntries"
              :key="entry.id"
              type="button"
              class="diff-row"
              :class="{ 'diff-row--active': entry.id === selectedId }"
              @click="selectedId = entry.id"
            >
              <StatusChip :label="statusLabel(entry)" :tone="statusTone(entry)" />
              <span class="mono diff-row__id">{{ entry.id }}</span>
              <span v-if="entry.changed_fields.length && entry.status === 'changed'" class="muted diff-row__fields">
                {{ entry.changed_fields.join(", ") }}
              </span>
            </button>
            <p v-if="!changedEntries.length" class="muted list-empty">这个筛选下没有任务。</p>
          </div>

          <div class="compare-detail">
            <template v-if="selected">
              <div class="detail-meta">
                <StatusChip :label="statusLabel(selected)" :tone="statusTone(selected)" />
                <span class="mono">{{ selected.id }}</span>
                <span v-if="selected.changed_fields.length && selected.status === 'changed'" class="muted">
                  字段：{{ selected.changed_fields.join(", ") }}
                </span>
              </div>
              <DiffBlock v-if="selected.diff" :diff="selected.diff" max-height="420px" />
              <p v-else class="muted">没有可展示的差异。</p>
            </template>
            <p v-else class="muted">选择左侧任务查看差异。</p>
          </div>
        </div>
      </template>
    </VaInnerLoading>

    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="close">关闭</VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.compare-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.compare-labels {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 600;
}

.compare-counts {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.compare-body {
  display: grid;
  grid-template-columns: minmax(220px, 300px) minmax(0, 1fr);
  gap: 16px;
  min-width: 0;
}

.compare-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  max-height: 460px;
  overflow: auto;
  padding-right: 4px;
}

.list-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.filter-btn {
  padding: 4px 10px;
  border: 1px solid var(--ease-line);
  border-radius: 999px;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.filter-btn--active {
  border-color: var(--ease-line-strong);
  background: var(--ease-hover);
  font-weight: 600;
}

.diff-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: var(--ease-radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.diff-row:hover {
  background: var(--ease-hover);
}

.diff-row--active {
  border-color: var(--ease-line-strong);
  background: var(--ease-surface-alt);
}

.diff-row__id {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.diff-row__fields {
  flex-basis: 100%;
  font-size: 12px;
}

.list-empty {
  margin: 8px 4px;
  font-size: 13px;
}

.compare-detail {
  min-width: 0;
  overflow: hidden;
}

.detail-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
  font-size: 13px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

@media (max-width: 767px) {
  .compare-body {
    grid-template-columns: 1fr;
  }

  .compare-list {
    max-height: 260px;
  }
}
</style>
