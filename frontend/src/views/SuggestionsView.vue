<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { useRouter } from "vue-router";

import AppCollapse from "../components/AppCollapse.vue";
import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import ApplyCandidateModal from "../components/ApplyCandidateModal.vue";
import DiffBlock from "../components/DiffBlock.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  applyCandidate,
  errorMessage,
  exportCandidate,
  getSuggestions,
  getSurfaceContent,
  patchCandidate,
  runAblation,
  verifyCandidate,
} from "../api";
import type { Ablation, Anchor, Suggestion, Verification, VerificationGroup } from "../types";

const props = defineProps<{ id: string }>();
const router = useRouter();
const toast = useAppToast();

const items = ref<Suggestion[]>([]);
const loading = ref(true);
const refreshing = ref(false);
const actingId = ref("");
const ablation = ref<Ablation | null>(null);
const ablationLoading = ref(false);

const applyOpen = ref(false);
const applyTarget = ref<Suggestion | null>(null);
const applyBusy = ref(false);

const anchorOpen = ref(false);
const anchorPreview = reactive({ path: "", anchor: null as Anchor | null, text: "", loading: false, error: "" });
const contentCache: Record<string, string[]> = {};

type Tone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

const STATUS_LABELS: Record<string, string> = {
  proposed: "待处理",
  accepted: "已接受",
  dismissed: "已忽略",
  verified: "已验证",
  weak: "证据不足",
  rejected: "未通过",
  unsupported: "不支持影子验证",
  error: "验证失败",
  exported: "已导出",
  applying: "写回中",
  applied: "已写回",
};

const VERDICT_LABELS: Record<string, string> = {
  verified: "已验证",
  weak: "证据不足",
  rejected: "未通过",
  unsupported: "不支持",
  error: "验证失败",
};

const GROUP_LABELS: Record<string, string> = {
  affected: "受影响任务",
  regression: "回归任务",
  holdout: "留出集",
};

const ablationColumns = [
  { key: "title", label: "候选" },
  { key: "related_experience", label: "命中经验", width: 100, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "without", label: "无经验状态", width: 130 },
  { key: "with", label: "有经验状态", width: 130 },
];

const evidenceColumns = [
  { key: "task", label: "任务", width: 120 },
  { key: "check", label: "断言" },
  { key: "expected", label: "期望" },
  { key: "observed", label: "观察" },
];

const verificationColumns = [
  { key: "task_id", label: "任务", width: 140 },
  { key: "before_score", label: "前分", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "after_score", label: "后分", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "before_passed", label: "前通过", width: 100 },
  { key: "after_passed", label: "后通过", width: 100 },
];

onMounted(load);

function statusLabel(status?: string): string {
  return STATUS_LABELS[status ?? ""] ?? status ?? "";
}

function statusTone(status?: string): Tone {
  if (status === "verified" || status === "exported" || status === "accepted" || status === "applied") {
    return "success";
  }
  if (status === "rejected") return "danger";
  if (status === "dismissed") return "secondary";
  return "warning";
}

function riskTone(risk: string): Tone {
  if (risk === "high") return "danger";
  if (risk === "medium") return "warning";
  return "success";
}

function verdictLabel(verification: Verification): string {
  const verdict = verification.verdict ?? (verification.ok ? "verified" : "rejected");
  return VERDICT_LABELS[verdict] ?? verdict;
}

function verdictTone(verification: Verification): Tone {
  const verdict = verification.verdict ?? (verification.ok ? "verified" : "rejected");
  if (verdict === "verified") return "success";
  if (verdict === "weak") return "warning";
  if (verdict === "rejected") return "danger";
  return "secondary";
}

// 旧 verify_json 没有 groups：把现有 tasks 视为 affected 组（见文档 §6.3）。
function legacyGroup(verification: Verification): VerificationGroup | null {
  const tasks = verification.tasks ?? [];
  if (!tasks.length) return null;
  return {
    task_ids: tasks.map((task) => task.task_id),
    before_avg: verification.before_avg ?? null,
    after_avg: verification.after_avg ?? null,
    delta: verification.delta ?? null,
    regressions: [],
  };
}

function verificationGroups(
  verification: Verification,
): { key: string; label: string; group: VerificationGroup }[] {
  if (verification.groups) {
    return (["affected", "regression", "holdout"] as const).map((key) => ({
      key,
      label: GROUP_LABELS[key],
      group: verification.groups![key],
    }));
  }
  const legacy = legacyGroup(verification);
  return legacy ? [{ key: "affected", label: GROUP_LABELS.affected, group: legacy }] : [];
}

function groupScore(group: VerificationGroup): string {
  if (!group.task_ids.length) return "无任务";
  return `${group.task_ids.length} 任务 · 前 ${group.before_avg ?? "—"} → 后 ${group.after_avg ?? "—"} · Δ ${group.delta ?? "—"}`;
}

// 与后端锁定口径一致：accepted/applied/exported 都不能再改状态
function isAcceptedOrApplied(item: Suggestion): boolean {
  return item.status === "accepted" || item.status === "applied" || item.status === "exported";
}

function isApplied(item: Suggestion): boolean {
  return item.status === "applied";
}

async function dismiss(item: Suggestion) {
  actingId.value = item.id;
  try {
    await patchCandidate(item.id, "dismissed");
    toast.success("已忽略该建议");
    await load();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    actingId.value = "";
  }
}

async function verify(item: Suggestion) {
  actingId.value = item.id;
  try {
    const result = await verifyCandidate(item.id);
    const verification = result.verification;
    if (verification.status === "verified") {
      toast.success("影子验证通过：受影响任务提升，回归集与留出集未回退");
    } else if (verification.status === "weak") {
      toast.warning(`影子验证证据不足：${verification.detail ?? "缺少留出集或提升未达门槛"}`);
    } else {
      toast.warning(`影子验证未通过：${verification.detail ?? verification.status}`);
    }
    await load();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    actingId.value = "";
  }
}

function openApply(item: Suggestion) {
  applyTarget.value = item;
  applyOpen.value = true;
}

async function confirmApply() {
  const target = applyTarget.value;
  if (!target) return;
  applyBusy.value = true;
  try {
    const result = await applyCandidate(target.id, { confirm: true });
    applyOpen.value = false;
    toast.success(
      result.eval?.status === "pending_reload"
        ? `已写回 ${result.change.files.length} 个文件；外部目标需重新构建/重启后，在变更记录中点击「重新评测」`
        : `已写回 ${result.change.files.length} 个文件，正在后台重跑受影响任务；可继续处理其他建议`,
    );
    await load();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    applyBusy.value = false;
  }
}

async function exportToOutbox(item: Suggestion) {
  actingId.value = item.id;
  try {
    const result = await exportCandidate(item.id);
    toast.success(result.has_diff ? `已导出 patch：${result.diff_path}` : `已导出说明：${result.preview_path}`);
    await load();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    actingId.value = "";
  }
}

async function loadAblation() {
  ablationLoading.value = true;
  try {
    ablation.value = await runAblation(props.id);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    ablationLoading.value = false;
  }
}

async function load(refresh = false) {
  if (refresh) refreshing.value = true;
  else loading.value = true;
  try {
    items.value = await getSuggestions(props.id, refresh);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    loading.value = false;
    refreshing.value = false;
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

function guidanceLines(guidance: string): string[] {
  return guidance
    .split("\n")
    .map((line) => line.replace(/^-\s*/, "").trim())
    .filter(Boolean);
}

async function copyDiff(diff: string) {
  try {
    await navigator.clipboard.writeText(diff);
    toast.success("diff 已复制");
  } catch {
    toast.warning("浏览器不允许剪贴板访问，请手动选择复制");
  }
}

function evidenceText(value?: string): string {
  return value ?? "—";
}

async function openAnchor(item: Suggestion, path: string, anchor: Anchor) {
  const projectId = item.project_id;
  if (!projectId) {
    toast.warning("缺少项目 ID，无法定位章节内容");
    return;
  }
  anchorPreview.path = path;
  anchorPreview.anchor = anchor;
  anchorPreview.text = "";
  anchorPreview.error = "";
  anchorOpen.value = true;
  anchorPreview.loading = true;
  try {
    let lines = contentCache[path];
    if (!lines) {
      const data = await getSurfaceContent(projectId, path);
      lines = data.text.replace(/\r\n/g, "\n").split("\n");
      contentCache[path] = lines;
    }
    anchorPreview.text = lines.slice(anchor.line_start - 1, anchor.line_end).join("\n");
  } catch (error) {
    anchorPreview.error = errorMessage(error);
  } finally {
    anchorPreview.loading = false;
  }
}
</script>

<template>
  <AppPageHeader
    title="建议中心"
    subtitle="基于本次评测证据生成的改进建议。"
    back
    back-label="返回评测"
    @back="router.push(`/runs/${props.id}`)"
  >
    <template #actions>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="refreshing" @click="load(true)">
        <AppIcon name="refresh" :size="16" />
        重新生成
      </VaButton>
    </template>
  </AppPageHeader>

  <div class="panel">
    <div class="ablation-head">
      <div>
        <h2 class="panel-title tight">RAG 经验库消融</h2>
        <p class="page-sub">
          同一批候选分别在没有经验库、以及附加历史经验教训的情况下影子重跑，对比验证通过率。
        </p>
      </div>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="ablationLoading" @click="loadAblation">运行消融对比</VaButton>
    </div>

    <div v-if="ablation" class="ablation-result">
      <div class="chip-row">
        <StatusChip
          :label="`无经验：${ablation.summary.without_experience.verified}/${ablation.summary.without_experience.candidates}（${ablation.summary.without_experience.rate}）`"
          tone="info"
        />
        <StatusChip
          :label="`有经验：${ablation.summary.with_experience.verified}/${ablation.summary.with_experience.candidates}（${ablation.summary.with_experience.rate}）`"
          tone="success"
        />
        <StatusChip
          :label="`通过率变化 ${ablation.summary.verified_rate_delta}`"
          :tone="ablation.summary.verified_rate_delta >= 0 ? 'success' : 'danger'"
        />
      </div>
      <div class="table-wrap">
        <VaDataTable class="ease-table" :items="ablation.candidates" :columns="ablationColumns">
          <template #cell(title)="{ rowData }">
            <span class="cell-strong">{{ rowData.title }}</span>
          </template>
          <template #cell(without)="{ rowData }">
            {{ statusLabel(rowData.without_experience.status) }}
          </template>
          <template #cell(with)="{ rowData }">
            {{ statusLabel(rowData.with_experience.status) }}
          </template>
        </VaDataTable>
      </div>
    </div>
  </div>

  <VaInnerLoading :loading="loading">
    <div v-if="items.length">
      <article v-for="item in items" :key="item.id" class="suggestion-card">
        <div class="suggestion-head">
          <div class="suggestion-info">
            <h2 class="suggestion-title">{{ item.title }}</h2>
            <div class="chip-row">
              <StatusChip :label="categoryLabel(item.category)" tone="info" />
              <StatusChip :label="`风险：${item.risk}`" :tone="riskTone(item.risk)" />
              <StatusChip
                v-if="item.guidance_style"
                :label="item.guidance_style === 'literal' ? '字面量指引（高风险）' : '抽象规则'"
                :tone="item.guidance_style === 'literal' ? 'danger' : 'info'"
              />
              <StatusChip v-if="item.overfit_risk === 'high'" label="过拟合风险：高" tone="danger" />
              <StatusChip
                v-else-if="item.overfit_risk === 'medium'"
                label="过拟合风险：中"
                tone="warning"
              />
              <StatusChip :label="`置信度 ${item.confidence}`" tone="info" />
              <StatusChip :label="statusLabel(item.status)" :tone="statusTone(item.status)" />
              <StatusChip
                v-if="!item.files.length"
                label="无可写文件"
                tone="secondary"
                title="建议内容已存在于源码中，或该类别只提供指引、没有可写的目标文件"
              />
            </div>
          </div>
          <div class="suggestion-actions">
            <div class="mono muted">{{ item.id }}</div>
            <div class="chip-row actions">
              <VaButton
                size="small"
                preset="secondary"
                class="ease-btn-outline"
                :loading="actingId === item.id"
                :disabled="isAcceptedOrApplied(item)"
                @click="dismiss(item)"
              >
                忽略
              </VaButton>
              <VaButton
                size="small"
                preset="secondary"
                class="ease-btn-outline"
                :loading="actingId === item.id"
                :disabled="isApplied(item)"
                @click="verify(item)"
              >
                影子验证
              </VaButton>
              <VaButton
                v-if="item.status === 'verified' && item.files.length"
                size="small"
                class="ease-btn-primary"
                :loading="applyBusy && applyTarget?.id === item.id"
                :disabled="actingId === item.id"
                @click="openApply(item)"
              >
                <AppIcon name="history" :size="16" />
                写回源码
              </VaButton>
              <VaButton
                size="small"
                preset="secondary"
                class="ease-btn-outline"
                :loading="actingId === item.id"
                :disabled="isApplied(item)"
                @click="exportToOutbox(item)"
              >
                导出 outbox
              </VaButton>
              <VaButton
                v-if="item.status === 'applied' && item.project_id"
                size="small"
                preset="secondary"
                class="ease-btn-outline"
                @click="router.push(`/projects/${item.project_id}/changes`)"
              >
                查看变更
              </VaButton>
            </div>
          </div>
        </div>

        <p class="suggestion-rationale">{{ item.rationale }}</p>

        <div v-if="guidanceLines(item.guidance).length" class="guidance-block">
          <h3 class="panel-title small">建议做法</h3>
          <ul class="guidance-list">
            <li v-for="(line, index) in guidanceLines(item.guidance)" :key="index">{{ line }}</li>
          </ul>
        </div>

        <div v-if="item.files.length" class="collapse-block">
          <AppCollapse v-for="file in item.files" :key="file.path" :title="`diff · ${file.path}`">
            <div v-if="file.anchors?.length" class="anchor-locator">
              <span class="anchor-locator__label">章节定位</span>
              <div class="chip-row">
                <button
                  v-for="anchor in file.anchors.slice(0, 20)"
                  :key="`${anchor.selector}-${anchor.line_start}`"
                  type="button"
                  class="anchor-chip"
                  @click="openAnchor(item, file.path, anchor)"
                >
                  <span class="mono">L{{ anchor.line_start }}-{{ anchor.line_end }}</span>
                  {{ anchor.title || anchor.selector }}
                </button>
              </div>
            </div>
            <div class="copy-row">
              <VaButton size="small" preset="secondary" class="ease-btn-outline" @click="copyDiff(file.diff)">
                <AppIcon name="copy" :size="16" />
                复制 diff
              </VaButton>
            </div>
            <DiffBlock :diff="file.diff" max-height="42vh" />
          </AppCollapse>
        </div>

        <div v-if="item.evidence.length" class="collapse-block">
          <AppCollapse :title="`证据 · ${item.evidence.length} 条`">
            <div class="table-wrap">
              <VaDataTable class="ease-table" :items="item.evidence" :columns="evidenceColumns">
                <template #cell(task)="{ rowData }">
                  <span class="mono">{{ rowData.task }}</span>
                </template>
                <template #cell(check)="{ rowData }">
                  <span class="mono">{{ rowData.check }}</span>
                </template>
                <template #cell(expected)="{ rowData }">{{ evidenceText(rowData.expected) }}</template>
                <template #cell(observed)="{ rowData }">{{ evidenceText(rowData.observed) }}</template>
              </VaDataTable>
            </div>
          </AppCollapse>
        </div>

        <div v-if="item.verification && item.verification.status" class="collapse-block">
          <AppCollapse :title="`影子验证 · ${statusLabel(item.verification.status)}`">
            <div class="chip-row verification-chips">
              <StatusChip
                :label="`结论：${verdictLabel(item.verification)}`"
                :tone="verdictTone(item.verification)"
              />
              <StatusChip
                :label="item.verification.detail ?? item.verification.status"
                :tone="verdictTone(item.verification)"
              />
              <StatusChip
                :label="`前 ${item.verification.before_avg ?? '—'} → 后 ${item.verification.after_avg ?? '—'}`"
                tone="info"
              />
              <StatusChip
                :label="`Δ ${item.verification.delta ?? '—'}`"
                :tone="(item.verification.delta ?? 0) >= 0 ? 'success' : 'danger'"
              />
              <StatusChip v-if="item.verification.holdout_missing" label="缺少留出集" tone="warning" />
            </div>
            <div v-if="verificationGroups(item.verification).length" class="verification-groups">
              <div
                v-for="row in verificationGroups(item.verification)"
                :key="row.key"
                class="verification-group-row"
              >
                <span class="verification-group-label">{{ row.label }}</span>
                <span class="mono">{{ groupScore(row.group) }}</span>
                <span v-if="row.group.regressions.length" class="mono muted">
                  回归：{{ row.group.regressions.join(", ") }}
                </span>
              </div>
            </div>
            <div v-if="item.verification.tasks?.length" class="table-wrap">
              <VaDataTable
                class="ease-table"
                :items="item.verification.tasks"
                :columns="verificationColumns"
              >
                <template #cell(task_id)="{ rowData }">
                  <span class="mono">{{ rowData.task_id }}</span>
                </template>
                <template #cell(before_passed)="{ rowData }">
                  {{ rowData.before_passed ? "是" : "否" }}
                </template>
                <template #cell(after_passed)="{ rowData }">
                  {{ rowData.after_passed ? "是" : "否" }}
                </template>
              </VaDataTable>
            </div>
            <pre v-if="item.verification.overlay" class="diff-block verification-overlay">{{ item.verification.overlay }}</pre>
          </AppCollapse>
        </div>

        <div v-if="item.related_experience?.length" class="collapse-block">
          <AppCollapse :title="`相关经验 · ${item.related_experience.length} 条`">
            <div
              v-for="exp in item.related_experience"
              :key="exp.id"
              class="related-experience"
            >
              <div class="chip-row related-head">
                <StatusChip :label="categoryLabel(exp.category)" tone="info" />
                <span class="cell-strong">{{ exp.title }}</span>
                <StatusChip v-if="exp.similarity" :label="`相似度 ${exp.similarity}`" tone="info" />
              </div>
              <p class="related-lesson">{{ exp.lesson }}</p>
            </div>
          </AppCollapse>
        </div>
      </article>
    </div>

    <div v-else-if="!loading" class="panel">
      <AppEmptyState
        icon="check"
        title="本次没有需要修改的地方"
        description="所有可打分任务都通过，或目标能力不足导致断言被跳过。可以先补齐能力接入再重新评测。"
      />
    </div>
  </VaInnerLoading>

  <ApplyCandidateModal v-model="applyOpen" :candidate="applyTarget" :busy="applyBusy" @confirm="confirmApply" />

  <VaModal v-model="anchorOpen" :title="anchorPreview.path" size="large" close-button hide-default-actions>
    <div v-if="anchorPreview.anchor" class="anchor-head">
      <StatusChip :label="anchorPreview.anchor.selector" tone="info" />
      <span class="cell-strong">{{ anchorPreview.anchor.title }}</span>
      <span class="mono muted">L{{ anchorPreview.anchor.line_start }}-{{ anchorPreview.anchor.line_end }}</span>
    </div>
    <div v-if="anchorPreview.loading" class="muted">加载中…</div>
    <VaAlert v-else-if="anchorPreview.error" :title="anchorPreview.error" color="warning" border="left" />
    <pre v-else class="diff-block anchor-preview">{{ anchorPreview.text }}</pre>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="anchorOpen = false">关闭</VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.ablation-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.panel-title.tight {
  margin-bottom: 4px;
}

.panel-title.small {
  font-size: 14px;
  margin-bottom: 8px;
}

/* The yellow rule marks panel-level headings only; this is a sub-label. */
.panel-title.small::before {
  content: none;
}

.ablation-result {
  margin-top: 16px;
}

.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.suggestion-info {
  min-width: 0;
  flex: 1;
}

.suggestion-head .chip-row {
  margin-top: 8px;
}

.suggestion-actions {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 8px;
}

.suggestion-actions .actions {
  justify-content: flex-end;
}

.cell-strong {
  font-weight: 500;
}

.guidance-block {
  margin-bottom: 16px;
}

.collapse-block {
  margin-top: 8px;
}

.copy-row {
  display: flex;
  justify-content: flex-end;
  margin-bottom: 8px;
}

.anchor-locator {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}

.anchor-locator__label {
  font-size: 12px;
  color: var(--ease-muted);
}

.anchor-chip {
  border: 1px solid var(--ease-line);
  background: var(--ease-surface-alt);
  color: inherit;
  border-radius: 999px;
  padding: 3px 10px;
  font-size: 12px;
  cursor: pointer;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.anchor-chip:hover {
  border-color: var(--va-primary);
  color: var(--va-primary);
}

.anchor-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}

.anchor-preview {
  max-height: 60vh;
  overflow: auto;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.verification-chips {
  margin-bottom: 12px;
}

.verification-groups {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 12px;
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

.verification-overlay {
  margin-top: 12px;
}

.related-experience {
  padding: 16px;
  margin-bottom: 8px;
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-md);
  background: var(--ease-surface-alt);
}

.related-head {
  align-items: center;
  margin-bottom: 8px;
}

.related-lesson {
  margin: 0;
  white-space: pre-wrap;
  font-size: 14px;
  line-height: 1.6;
}

@media (max-width: 639px) {
  .ablation-head {
    flex-direction: column;
  }

  .suggestion-actions {
    align-items: flex-start;
    width: 100%;
  }

  .suggestion-actions .actions {
    justify-content: flex-start;
  }
}
</style>
