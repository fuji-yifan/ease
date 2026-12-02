<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import AppCollapse from "../components/AppCollapse.vue";
import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import DiffBlock from "../components/DiffBlock.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  ApiRequestError,
  errorMessage,
  getChange,
  getProject,
  listChanges,
  reevaluateChange,
  rollbackChange,
} from "../api";
import type { ChangeEval, ChangeFile, ChangeRecord, VerificationGroup, VerificationTask } from "../types";
import { formatDateTime } from "../utils/datetime";

const props = defineProps<{ id: string }>();
const route = useRoute();
const router = useRouter();
const toast = useAppToast();

const projectName = ref("");
const items = ref<ChangeRecord[]>([]);
const loading = ref(true);
const refreshing = ref(false);

const detailOpen = ref(false);
const detail = ref<ChangeRecord | null>(null);
const detailLoading = ref(false);

// 返回建议中心：优先取 URL 指定（?change=）的记录，其次当前详情，最后最新一条
const suggestionRunId = computed(() => {
  const wanted = String(route.query.change ?? "");
  const hit = wanted ? items.value.find((item) => item.id === wanted) : null;
  return hit?.run_id || detail.value?.run_id || items.value[0]?.run_id || "";
});

const rollbackOpen = ref(false);
const rollbackTarget = ref<ChangeRecord | null>(null);
const rollbackBusy = ref(false);
const rollbackForce = ref(false);
const reevalBusy = ref(false);

type Tone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

const STATUS_LABELS: Record<string, string> = {
  applying: "写回中",
  applied: "已写回",
  rolled_back: "已回退",
  conflict: "有冲突",
  failed: "写回失败",
};

const EVAL_LABELS: Record<string, string> = {
  pending: "排队中",
  pending_reload: "待重载",
  running: "评测中",
  completed: "已完成",
  error: "评测失败",
  unsupported: "无法评测",
  cancelled: "已取消",
};

const VERDICT_LABELS: Record<string, string> = {
  verified: "已验证",
  weak: "证据不足",
  rejected: "未通过",
  unsupported: "不支持",
  error: "验证失败",
};

function evalVerdictLabel(change: ChangeRecord): string {
  const verdict = change.eval?.verdict ?? "";
  if (!verdict) return "—";
  return VERDICT_LABELS[verdict] ?? verdict;
}

function evalVerdictTone(change: ChangeRecord): Tone {
  const verdict = change.eval?.verdict ?? "";
  if (verdict === "verified") return "success";
  if (verdict === "weak") return "warning";
  if (verdict === "rejected") return "danger";
  return "secondary";
}

const GROUP_LABELS: Record<string, string> = {
  affected: "受影响集",
  regression: "回归集",
  holdout: "留出集",
};

// P0 写入的 verify_json 还没有 groups：把 affected 总数视为唯一分组。
function changeGroups(evalState?: ChangeEval | null): { key: string; label: string; group: VerificationGroup }[] {
  if (!evalState) return [];
  if (evalState.groups) {
    return (["affected", "regression", "holdout"] as const).map((key) => ({
      key,
      label: GROUP_LABELS[key],
      group: evalState.groups![key],
    }));
  }
  if (!evalState.tasks?.length) return [];
  return [
    {
      key: "affected",
      label: GROUP_LABELS.affected,
      group: {
        task_ids: evalState.tasks.map((task) => task.task_id),
        before_avg: evalState.before_avg ?? null,
        after_avg: evalState.after_avg ?? null,
        delta: evalState.delta ?? null,
        regressions: evalState.regressions ?? [],
      },
    },
  ];
}

function groupScore(group: VerificationGroup): string {
  if (!group.task_ids.length) return "无任务";
  return `${group.task_ids.length} 任务 · 前 ${group.before_avg ?? "—"} → 后 ${group.after_avg ?? "—"} · Δ ${group.delta ?? "—"}`;
}

const changeColumns = [
  { key: "created_at", label: "时间", width: 170 },
  { key: "candidate", label: "候选" },
  { key: "status", label: "状态", width: 110 },
  { key: "files", label: "文件", width: 230 },
  { key: "ranges", label: "行范围", width: 220 },
  { key: "score", label: "分数", width: 180 },
  { key: "actions", label: "操作", width: 96, thAlign: "right" as const, tdAlign: "right" as const },
];

const evalColumns = [
  { key: "task_id", label: "任务", width: 140 },
  { key: "before_score", label: "前分", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "after_score", label: "后分", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "before_passed", label: "前通过", width: 100 },
  { key: "after_passed", label: "后通过", width: 100 },
];

const fileColumns = [
  { key: "path", label: "文件" },
  { key: "ranges", label: "行范围", width: 220 },
  { key: "changes", label: "增删", width: 120, thAlign: "right" as const, tdAlign: "right" as const },
];

let listTimer: number | undefined;
let detailTimer: number | undefined;
let attempts = 0;

const hasPendingEval = computed(() =>
  items.value.some((item) => ["pending", "running"].includes(String(item.eval?.status ?? ""))),
);

onMounted(load);
onUnmounted(() => {
  window.clearTimeout(listTimer);
  window.clearTimeout(detailTimer);
});

function statusLabel(status?: string): string {
  return STATUS_LABELS[status ?? ""] ?? status ?? "";
}

function statusTone(status?: string): Tone {
  if (status === "applied") return "success";
  if (status === "rolled_back") return "info";
  if (status === "conflict" || status === "failed") return "danger";
  return "warning";
}

function evalTone(status?: string): Tone {
  if (status === "completed") return "success";
  if (status === "error") return "danger";
  if (status === "cancelled" || status === "unsupported") return "secondary";
  return "warning";
}

function firstPath(change: ChangeRecord): string {
  return change.files[0]?.path ?? "—";
}

function rangeSummary(file?: ChangeFile): string {
  if (!file) return "—";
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

function changeStats(file?: ChangeFile): string {
  if (!file) return "—";
  return `+${file.added_lines} / −${file.removed_lines}`;
}

function scoreText(change: ChangeRecord): string {
  const evalState = change.eval ?? {};
  if (evalState.before_avg === undefined && evalState.after_avg === undefined) return "—";
  return `${evalState.before_avg ?? "—"} → ${evalState.after_avg ?? "—"}`;
}

function deltaText(change: ChangeRecord): string {
  const delta = change.eval?.delta;
  if (delta === undefined || delta === null) return "";
  return `${delta >= 0 ? "+" : ""}${delta}`;
}

async function load(isRefresh = false) {
  if (isRefresh) refreshing.value = true;
  else loading.value = true;
  try {
    if (!projectName.value) {
      const project = await getProject(props.id).catch(() => null);
      projectName.value = project?.name ?? "";
    }
    items.value = await listChanges(props.id);
    attempts = 0;
    applyPendingQuery();
    scheduleList();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    loading.value = false;
    refreshing.value = false;
  }
}

function applyPendingQuery() {
  const wanted = String(route.query.change ?? "");
  if (!wanted || detailOpen.value) return;
  const match = items.value.find((item) => item.id === wanted);
  if (match) void openDetail(match);
}

function scheduleList() {
  window.clearTimeout(listTimer);
  if (!hasPendingEval.value || attempts >= 120) return;
  attempts += 1;
  listTimer = window.setTimeout(() => {
    void load(false);
  }, 2000);
}

async function openDetail(change: ChangeRecord) {
  detailOpen.value = true;
  detail.value = change;
  await refreshDetail();
}

async function refreshDetail() {
  if (!detail.value) return;
  const targetId = detail.value.id;
  detailLoading.value = true;
  try {
    detail.value = await getChange(targetId);
    scheduleDetail();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    detailLoading.value = false;
  }
}

function scheduleDetail() {
  window.clearTimeout(detailTimer);
  const state = String(detail.value?.eval?.status ?? "");
  if (!detailOpen.value || !["pending", "running"].includes(state)) return;
  detailTimer = window.setTimeout(() => {
    void refreshDetail();
  }, 2000);
}

function closeDetail() {
  detailOpen.value = false;
  detail.value = null;
  window.clearTimeout(detailTimer);
}

function openRollback(change: ChangeRecord) {
  rollbackTarget.value = change;
  rollbackForce.value = false;
  rollbackOpen.value = true;
}

async function confirmRollback() {
  if (!rollbackTarget.value) return;
  rollbackBusy.value = true;
  const targetId = rollbackTarget.value.id;
  try {
    const result = await rollbackChange(targetId, { confirm: true, force: rollbackForce.value });
    toast.success(`已回退 ${result.change.files.length} 个文件`);
    rollbackOpen.value = false;
    closeDetail();
    await load();
  } catch (error) {
    if (error instanceof ApiRequestError && error.code === "ROLLBACK_CONFLICT") {
      rollbackForce.value = true;
      toast.warning("文件在写回后被修改；勾选「强制回滚」后再次确认");
    } else {
      toast.error(errorMessage(error));
    }
  } finally {
    rollbackBusy.value = false;
  }
}

function evalTasks(change: ChangeRecord): VerificationTask[] {
  return change.eval?.tasks ?? [];
}

function canReevaluate(change: ChangeRecord | null): boolean {
  if (!change || change.status !== "applied") return false;
  return !["pending", "running"].includes(String(change.eval?.status ?? ""));
}

async function triggerReevaluate() {
  if (!detail.value || reevalBusy.value) return;
  reevalBusy.value = true;
  try {
    await reevaluateChange(detail.value.id);
    toast.success("已开始重新评测，完成后会自动刷新");
    await refreshDetail();
    void load(false);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    reevalBusy.value = false;
  }
}
</script>

<template>
  <AppPageHeader
    title="变更记录"
    :subtitle="projectName ? `${projectName} · 写回源码的审计记录与回退入口` : '写回源码的审计记录与回退入口'"
    back
    back-label="返回项目"
    @back="router.push(`/projects/${props.id}`)"
  >
    <template #actions>
      <VaButton
        v-if="suggestionRunId"
        preset="secondary"
        class="ease-btn-outline"
        @click="router.push(`/runs/${suggestionRunId}/suggestions`)"
      >
        返回建议中心
      </VaButton>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="refreshing" @click="load(true)">
        <AppIcon name="refresh" :size="16" />
        刷新
      </VaButton>
    </template>
  </AppPageHeader>

  <VaAlert color="info" border="left" title="默认安全回退" class="block-gap">
    每条记录都带有写回前快照。回退会恢复精确字节与文件权限；若文件在写回后被手动修改，默认拒绝回滚，需要显式勾选强制模式。
  </VaAlert>

  <div class="panel">
    <VaInnerLoading :loading="loading">
      <div v-if="items.length" class="table-wrap">
        <VaDataTable class="ease-table" :items="items" :columns="changeColumns" hoverable>
          <template #cell(created_at)="{ rowData }">
            <span class="mono">{{ formatDateTime(rowData.created_at) }}</span>
          </template>
          <template #cell(candidate)="{ rowData }">
            <div class="cell-strong">{{ rowData.candidate_title || rowData.candidate_id }}</div>
            <div class="mono muted">{{ rowData.candidate_id }}</div>
          </template>
          <template #cell(status)="{ rowData }">
            <StatusChip :label="statusLabel(rowData.status)" :tone="statusTone(rowData.status)" />
          </template>
          <template #cell(files)="{ rowData }">
            <div class="mono">{{ rowData.files.length }} 个文件</div>
            <div class="mono muted">{{ firstPath(rowData) }}</div>
          </template>
          <template #cell(ranges)="{ rowData }">
            <span class="mono muted">{{ rangeSummary(rowData.files[0]) }}</span>
          </template>
          <template #cell(score)="{ rowData }">
            <div class="mono">{{ scoreText(rowData) }}</div>
            <div class="muted eval-line">
              <span>{{ deltaText(rowData) }}</span>
              <StatusChip
                :label="EVAL_LABELS[rowData.eval?.status] ?? rowData.eval?.status ?? '—'"
                :tone="evalTone(rowData.eval?.status)"
              />
              <StatusChip v-if="rowData.eval?.degraded" label="未达门槛" tone="warning" />
            </div>
          </template>
          <template #cell(actions)="{ rowData }">
            <div class="actions-cell">
              <button type="button" class="ease-icon-btn" title="详情" aria-label="详情" @click="openDetail(rowData)">
                <AppIcon name="eye" :size="16" />
              </button>
              <button
                v-if="rowData.status === 'applied' || rowData.status === 'conflict'"
                type="button"
                class="ease-icon-btn"
                title="回滚"
                aria-label="回滚"
                @click="openRollback(rowData)"
              >
                <AppIcon name="history" :size="16" />
              </button>
            </div>
          </template>
        </VaDataTable>
      </div>
      <AppEmptyState
        v-else-if="!loading"
        icon="history"
        title="还没有写回记录"
        description="在建议中心对已验证的候选点击「写回源码」，这里会记录每次变更的文件、行范围与写回后的评测分数。"
      />
    </VaInnerLoading>
  </div>

  <VaModal v-model="detailOpen" title="变更详情" size="large" close-button hide-default-actions @update:model-value="!$event && closeDetail()">
    <VaInnerLoading :loading="detailLoading">
      <template v-if="detail">
        <div class="chip-row detail-meta">
          <StatusChip :label="statusLabel(detail.status)" :tone="statusTone(detail.status)" />
          <StatusChip
            :label="EVAL_LABELS[detail.eval?.status] ?? detail.eval?.status ?? '—'"
            :tone="evalTone(detail.eval?.status)"
          />
          <StatusChip :label="`目标：${detail.target_name || '—'}`" tone="info" />
          <StatusChip :label="detail.target_lifecycle === 'managed' ? '托管启动' : '外部服务'" tone="info" />
          <span class="mono muted">{{ detail.id }}</span>
        </div>

        <VaAlert v-if="detail.warning" color="warning" border="left" :title="detail.warning" class="block-gap" />
        <VaAlert
          v-if="detail.eval?.status === 'pending_reload'"
          color="warning"
          border="left"
          title="外部目标需要手动重载"
          class="block-gap"
        >
          写回已落盘，但运行中的外部服务仍在使用旧代码。请重新构建并重启目标服务，然后点击下方「重新评测」记录真实分数。
        </VaAlert>
        <VaAlert
          v-if="detail.eval?.degraded"
          color="warning"
          border="left"
          title="写回后复评未达提升门槛"
          class="block-gap"
        >
          变更已写回，但复评结论为「{{ evalVerdictLabel(detail) }}」：{{ detail.eval?.detail ?? "受影响任务未提升或存在回归" }}。建议检查任务或使用「回滚变更」恢复。
          <div v-if="changeGroups(detail.eval).length" class="verification-groups">
            <div v-for="row in changeGroups(detail.eval)" :key="row.key" class="verification-group-row">
              <span class="verification-group-label">{{ row.label }}</span>
              <span class="mono">{{ groupScore(row.group) }}</span>
              <span v-if="row.group.regressions.length" class="mono muted">
                回归：{{ row.group.regressions.join(", ") }}
              </span>
            </div>
          </div>
        </VaAlert>
        <VaAlert v-if="detail.error" color="danger" border="left" :title="detail.error" class="block-gap" />

        <h3 class="panel-title small">文件与行范围</h3>
        <div class="table-wrap block-gap">
          <VaDataTable class="ease-table" :items="detail.files" :columns="fileColumns">
            <template #cell(path)="{ rowData }">
              <span class="mono">{{ rowData.path }}</span>
            </template>
            <template #cell(ranges)="{ rowData }">
              <span class="mono muted">{{ rangeSummary(rowData) }}</span>
            </template>
            <template #cell(changes)="{ rowData }">
              <span class="mono">{{ changeStats(rowData) }}</span>
            </template>
          </VaDataTable>
        </div>

        <div class="collapse-block">
          <AppCollapse v-for="file in detail.files" :key="file.path" :title="`diff · ${file.path}`">
            <DiffBlock v-if="file.diff" :diff="file.diff" max-height="46vh" />
            <p v-else class="muted">重新打开详情以加载 diff。</p>
          </AppCollapse>
        </div>

        <h3 class="panel-title small eval-title">写回后评测</h3>
        <div class="chip-row block-gap">
          <StatusChip
            v-if="detail.eval?.verdict"
            :label="`结论：${evalVerdictLabel(detail)}`"
            :tone="evalVerdictTone(detail)"
          />
          <StatusChip :label="`前 ${detail.eval?.before_avg ?? '—'} → 后 ${detail.eval?.after_avg ?? '—'}`" tone="info" />
          <StatusChip
            :label="`Δ ${deltaText(detail) || '—'}`"
            :tone="(detail.eval?.delta ?? 0) >= 0 ? 'success' : 'danger'"
          />
          <StatusChip
            v-if="detail.eval?.detail"
            :label="detail.eval.detail"
            :tone="detail.eval?.ok ? 'success' : 'warning'"
          />
        </div>
        <div v-if="evalTasks(detail).length" class="table-wrap">
          <VaDataTable class="ease-table" :items="evalTasks(detail)" :columns="evalColumns">
            <template #cell(task_id)="{ rowData }">
              <span class="mono">{{ rowData.task_id }}</span>
            </template>
            <template #cell(before_passed)="{ rowData }">{{ rowData.before_passed ? "是" : "否" }}</template>
            <template #cell(after_passed)="{ rowData }">{{ rowData.after_passed ? "是" : "否" }}</template>
          </VaDataTable>
        </div>
      </template>
    </VaInnerLoading>

    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="closeDetail">关闭</VaButton>
        <VaButton
          v-if="canReevaluate(detail)"
          preset="secondary"
          class="ease-btn-outline"
          :loading="reevalBusy"
          @click="triggerReevaluate"
        >
          <AppIcon name="refresh" :size="16" />
          重新评测
        </VaButton>
        <VaButton
          v-if="detail && (detail.status === 'applied' || detail.status === 'conflict')"
          preset="secondary"
          class="ease-btn-outline"
          @click="openRollback(detail)"
        >
          <AppIcon name="history" :size="16" />
          回滚变更
        </VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="rollbackOpen" title="回滚这次变更" close-button hide-default-actions>
    <VaAlert color="warning" border="left" title="将恢复写回前的精确字节" class="block-gap">
      下方文件会恢复为写回前的内容与权限。若文件在写回后被修改，默认拒绝回滚；勾选强制模式会覆盖这些修改。
    </VaAlert>
    <ul class="rollback-list">
      <li v-for="file in rollbackTarget?.files ?? []" :key="file.path">
        <span class="mono">{{ file.path }}</span>
        <span class="mono muted">{{ rangeSummary(file) }}</span>
      </li>
    </ul>
    <VaCheckbox v-model="rollbackForce" label="强制回滚（会覆盖写回后的手动修改）" class="force-check" />

    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="rollbackBusy" @click="rollbackOpen = false">
          取消
        </VaButton>
        <VaButton
          preset="secondary"
          class="ease-btn-outline"
          :class="{ 'ease-btn-danger': rollbackForce }"
          :loading="rollbackBusy"
          @click="confirmRollback"
        >
          确认回滚
        </VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.cell-strong {
  font-weight: 500;
}

.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.detail-meta {
  margin-bottom: 16px;
}

.eval-line {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  font-size: 12px;
}

.verification-groups {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
}

.verification-group-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 10px;
  padding: 6px 12px;
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-md);
  background: var(--ease-surface-alt);
}

.verification-group-label {
  font-size: 12px;
  color: var(--ease-muted);
}

.actions-cell {
  display: flex;
  gap: 4px;
  justify-content: flex-end;
}

.panel-title.small {
  font-size: 14px;
  margin-bottom: 8px;
}

.panel-title.small::before {
  content: none;
}

.eval-title {
  margin-top: 16px;
}

.collapse-block {
  margin-top: 8px;
}

.rollback-list {
  margin: 0 0 16px;
  padding: 0;
  list-style: none;
}

.rollback-list li {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px solid var(--ease-line);
  font-size: 14px;
}

.force-check {
  margin-top: 8px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
