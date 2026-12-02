<script setup lang="ts">
import { computed } from "vue";

import AppIcon from "./AppIcon.vue";
import DiffBlock from "./DiffBlock.vue";
import type { Suggestion, SuggestionFile } from "../types";

const props = defineProps<{
  modelValue: boolean;
  candidate: Suggestion | null;
  busy: boolean;
}>();

const emit = defineEmits<{
  "update:modelValue": [boolean];
  confirm: [];
}>();

const files = computed(() => props.candidate?.files ?? []);
const totalAdded = computed(() => files.value.reduce((sum, file) => sum + (file.added_lines ?? 0), 0));
const totalRemoved = computed(() => files.value.reduce((sum, file) => sum + (file.removed_lines ?? 0), 0));

function close() {
  if (props.busy) return;
  emit("update:modelValue", false);
}

function hunkRanges(file: SuggestionFile): string {
  const hunks = file.hunks ?? [];
  if (!hunks.length) return "整文件";
  return hunks
    .map((hunk) => {
      const oldEnd = hunk.old_start + Math.max(hunk.old_count, 1) - 1;
      const newEnd = hunk.new_start + Math.max(hunk.new_count, 1) - 1;
      return `L${hunk.old_start}–${oldEnd} → L${hunk.new_start}–${newEnd}`;
    })
    .join("，");
}
</script>

<template>
  <VaModal
    :model-value="modelValue"
    title="确认写回源码"
    size="large"
    close-button
    hide-default-actions
    @update:model-value="emit('update:modelValue', $event)"
  >
    <VaAlert color="warning" border="left" title="写回会修改项目源码" class="block-gap">
      EASE 会在写回前创建快照，记录每个文件的精确字节与权限；之后可在「变更记录」页一键回退。
      写回范围仅限 project.yaml 的 surfaces 声明，且只会插入或替换 EASE 建议块。
      若源码在建议生成后又被其他写回修改，EASE 会自动把本条建议合并到文件最新内容上（下方 diff 可能略有过期），不会覆盖已有改动。
      若目标是外部服务，写回后需要重新构建/重启该服务，再到「变更记录」点击「重新评测」。
    </VaAlert>

    <div v-if="candidate" class="apply-head">
      <div class="chip-row">
        <span class="cell-strong">{{ candidate.title }}</span>
        <span class="mono muted">{{ candidate.id }}</span>
      </div>
      <p class="muted apply-stats">
        {{ files.length }} 个文件 · <span class="diff-add">+{{ totalAdded }}</span>
        <span class="diff-del">−{{ totalRemoved }}</span>
      </p>
    </div>

    <div v-for="file in files" :key="file.path" class="apply-file">
      <div class="apply-file__head">
        <span class="mono">{{ file.path }}</span>
        <span class="mono muted">{{ hunkRanges(file) }}</span>
      </div>
      <DiffBlock :diff="file.diff" max-height="42vh" />
    </div>

    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="busy" @click="close">取消</VaButton>
        <VaButton class="ease-btn-primary" :loading="busy" @click="emit('confirm')">
          <AppIcon name="check" :size="16" />
          确认写回
        </VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.apply-head {
  margin-bottom: 16px;
}

.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.cell-strong {
  font-weight: 500;
}

.apply-stats {
  margin: 8px 0 0;
  font-size: 14px;
}

.diff-add {
  color: var(--ease-success-ink);
}

.diff-del {
  color: var(--ease-danger-ink);
}

.apply-file {
  margin-bottom: 16px;
}

.apply-file__head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
  font-size: 12px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
