<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import LoadErrorState from "../components/LoadErrorState.vue";
import StatusChip from "../components/StatusChip.vue";
import TasksetCompareDialog from "../components/TasksetCompareDialog.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  createRun,
  deleteTaskset,
  deleteTasksetGate,
  errorMessage,
  generateTaskset,
  getTasksetGate,
  getTasksetVersion,
  listRuns,
  listTasksets,
  listTasksetVersions,
  previewTaskset,
  putTasksetGate,
  renameTaskset,
  saveTaskset,
} from "../api";
import { useEaseStore } from "../stores/ease";
import type {
  GateConfig,
  Run,
  RunSummary,
  TasksetDraft,
  TasksetEntry,
  TasksetGate,
  TasksetLastRun,
  TasksetPreview,
  TasksetVersionDetail,
  TasksetVersionListing,
  TasksetVersionSummary,
} from "../types";
import { formatDateShort, formatDateTime } from "../utils/datetime";

type ChipTone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

const store = useEaseStore();
const route = useRoute();
const router = useRouter();
const toast = useAppToast();

const projectId = ref("");
const projectsError = ref("");
const tasksets = ref<TasksetEntry[]>([]);
const selectedPath = ref("");
const listLoading = ref(false);
const previewLoading = ref(false);
const runsLoading = ref(false);
const preview = ref<TasksetPreview | null>(null);
const recentRuns = ref<Run[]>([]);
const starting = ref(false);
const form = reactive({ target: "" });
const listQuery = ref("");
const taskQuery = ref("");

const genVisible = ref(false);
const genLoading = ref(false);
const saving = ref(false);
const genProject = ref("");
const genMode = ref<"rules" | "auto" | "llm">("rules");
const genLimit = ref(12);
const genName = ref("generated.jsonl");
const genOverwrite = ref(false);
const draft = ref<TasksetDraft | null>(null);

const renameOpen = ref(false);
const renameTarget = ref<TasksetEntry | null>(null);
const renameName = ref("");
const renameBusy = ref(false);

const deleteOpen = ref(false);
const deleteTarget = ref<TasksetEntry | null>(null);
const deleteBusy = ref(false);

const versions = ref<TasksetVersionListing | null>(null);
const versionsLoading = ref(false);
const versionDetailOpen = ref(false);
const versionDetailLoading = ref(false);
const versionDetail = ref<TasksetVersionDetail | null>(null);
const compareOpen = ref(false);
const compareFrom = ref("");
const compareTo = ref("");
const versionStartingId = ref("");

const gateLoading = ref(false);
const gateSaving = ref(false);
const gateConfigured = ref(false);
const gateError = ref("");
const gateForm = reactive({
  minPassRate: "",
  minScore: "",
  maxP95Ms: "",
  maxCostUsd: "",
  noRegression: false,
  baseline: "",
  tags: "",
  tagMode: "any" as "any" | "all",
  riskVeto: true,
});

const selectedProject = computed(() => store.projectById(projectId.value) ?? null);
const selectedEntry = computed(
  () => tasksets.value.find((item) => item.path === selectedPath.value) ?? null,
);

const versionBadge = computed<{ label: string; tone: ChipTone } | null>(() => {
  const state = versions.value;
  if (!state) return null;
  if (state.file_state === "missing") return { label: "文件已删除（历史保留）", tone: "danger" };
  if (state.file_state === "untracked") return { label: "尚无快照", tone: "secondary" };
  if (state.file_state === "modified") return { label: "文件已修改，尚未评测", tone: "warning" };
  const current = state.versions.find((item) => item.id === state.current_version_id);
  if (!current) return { label: "尚无快照", tone: "secondary" };
  return { label: `v${current.version} · ${state.file_hash.slice(0, 8)}`, tone: "success" };
});

const filteredTasksets = computed(() => {
  const query = listQuery.value.trim().toLowerCase();
  if (!query) return tasksets.value;
  return tasksets.value.filter((item) => item.name.toLowerCase().includes(query));
});

const filteredTasks = computed(() => {
  const tasks = preview.value?.tasks ?? [];
  const query = taskQuery.value.trim().toLowerCase();
  if (!query) return tasks;
  return tasks.filter((task) =>
    [String(task.id ?? ""), String(task.input ?? ""), JSON.stringify(task.turns ?? [])]
      .join(" ")
      .toLowerCase()
      .includes(query),
  );
});

const taskColumns = [
  { key: "id", label: "ID", width: 130 },
  { key: "input", label: "输入" },
  { key: "assertions", label: "断言" },
];

const modeOptions = [
  { text: "规则生成（离线）", value: "rules" },
  { text: "规则 + LLM（有 key 才用）", value: "auto" },
  { text: "仅 LLM", value: "llm" },
];

const STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  preparing: "准备中",
  running: "运行中",
  finished: "已完成",
  error: "失败",
  cancelled: "已取消",
};

onMounted(async () => {
  await loadProjects();
  await selectDefaultProject();
});

async function loadProjects(force = false) {
  try {
    await store.loadProjects(force);
    projectsError.value = "";
  } catch (error) {
    projectsError.value = errorMessage(error);
    toast.error(projectsError.value);
  }
}

async function retryProjects() {
  await loadProjects(true);
  await selectDefaultProject();
}

async function selectDefaultProject() {
  const fromQuery = typeof route.query.project === "string" ? route.query.project : "";
  const preferred = [fromQuery, store.lastProjectId].find(
    (id) => id && store.projectById(id),
  );
  projectId.value = preferred ?? store.projects[0]?.id ?? "";
  if (projectId.value) {
    store.rememberProject(projectId.value);
    form.target = selectedProject.value?.targets[0]?.name ?? "";
    await loadTasksets();
  }
}

function onProjectChange(value: string) {
  projectId.value = value;
  store.rememberProject(value);
  form.target = selectedProject.value?.targets[0]?.name ?? "";
  selectedPath.value = "";
  preview.value = null;
  recentRuns.value = [];
  listQuery.value = "";
  taskQuery.value = "";
  resetVersions();
  if (value) loadTasksets();
}

async function loadTasksets(preferredPath = "") {
  const id = projectId.value;
  if (!id) {
    tasksets.value = [];
    selectedPath.value = "";
    preview.value = null;
    recentRuns.value = [];
    resetVersions();
    return;
  }
  listLoading.value = true;
  try {
    const listing = await listTasksets(id);
    if (id !== projectId.value) return;
    tasksets.value = listing.tasksets;
    const desired = preferredPath || store.tasksetFor(id) || store.taskset;
    const match = tasksets.value.find((item) => item.path === desired);
    await selectTaskset((match ?? tasksets.value[0])?.path ?? "");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    listLoading.value = false;
  }
}

async function selectTaskset(path: string) {
  selectedPath.value = path;
  taskQuery.value = "";
  if (!path) {
    preview.value = null;
    recentRuns.value = [];
    resetGateForm();
    resetVersions();
    return;
  }
  const project = projectId.value;
  const name = path.split(/[\\/]/).pop() ?? "";
  store.rememberProjectTaskset(project, path);
  previewLoading.value = true;
  runsLoading.value = true;
  gateLoading.value = true;
  versionsLoading.value = true;
  const [previewResult, runsResult, gateResult, versionsResult] = await Promise.allSettled([
    previewTaskset(path),
    listRuns({ project_id: project, taskset: path, limit: 8 }),
    getTasksetGate(project, name),
    listTasksetVersions(project, name),
  ]);
  if (selectedPath.value !== path || projectId.value !== project) return;
  versions.value = versionsResult.status === "fulfilled" ? versionsResult.value : null;
  versionsLoading.value = false;
  if (previewResult.status === "fulfilled") {
    preview.value = previewResult.value;
    if (preview.value.errors.length) {
      toast.warning(`有 ${preview.value.errors.length} 行无法解析`);
    }
  } else {
    preview.value = null;
    toast.error(errorMessage(previewResult.reason));
  }
  recentRuns.value = runsResult.status === "fulfilled" ? runsResult.value : [];
  if (gateResult.status === "fulfilled") {
    applyGate(gateResult.value);
  } else {
    resetGateForm();
    gateError.value = errorMessage(gateResult.reason);
  }
  previewLoading.value = false;
  runsLoading.value = false;
  gateLoading.value = false;
}

function resetVersions() {
  versions.value = null;
  versionsLoading.value = false;
  versionDetail.value = null;
  versionDetailOpen.value = false;
  compareOpen.value = false;
}

function resetGateForm() {
  gateConfigured.value = false;
  gateError.value = "";
  gateForm.minPassRate = "";
  gateForm.minScore = "";
  gateForm.maxP95Ms = "";
  gateForm.maxCostUsd = "";
  gateForm.noRegression = false;
  gateForm.baseline = "";
  gateForm.tags = "";
  gateForm.tagMode = "any";
  gateForm.riskVeto = true;
}

function applyGate(result: TasksetGate) {
  gateError.value = "";
  const gate = result.gate;
  gateConfigured.value = Boolean(gate);
  gateForm.minPassRate = gate?.min_pass_rate == null ? "" : String(gate.min_pass_rate);
  gateForm.minScore = gate?.min_score == null ? "" : String(gate.min_score);
  gateForm.maxP95Ms = gate?.max_p95_ms == null ? "" : String(gate.max_p95_ms);
  gateForm.maxCostUsd = gate?.max_cost_usd == null ? "" : String(gate.max_cost_usd);
  gateForm.noRegression = Boolean(gate?.no_regression);
  gateForm.baseline = gate?.baseline ?? "";
  gateForm.tags = (gate?.tags ?? []).join(", ");
  gateForm.tagMode = gate?.tag_mode === "all" ? "all" : "any";
  gateForm.riskVeto = gate?.risk_veto !== false;
}

function numericOrNull(raw: string, label: string): number | null | undefined {
  const text = raw.trim();
  if (!text) return null;
  const value = Number(text);
  if (!Number.isFinite(value)) {
    toast.warning(`${label} 需要填数字`);
    return undefined;
  }
  return value;
}

function buildGate(): GateConfig | null {
  const minPassRate = numericOrNull(gateForm.minPassRate, "最低通过率");
  const minScore = numericOrNull(gateForm.minScore, "最低平均分");
  const maxP95 = numericOrNull(gateForm.maxP95Ms, "p95 上限");
  const maxCost = numericOrNull(gateForm.maxCostUsd, "成本上限");
  if ([minPassRate, minScore, maxP95, maxCost].some((value) => value === undefined)) return null;
  return {
    strict: null,
    min_pass_rate: minPassRate,
    min_score: minScore,
    max_p95_ms: maxP95 == null ? null : Math.round(maxP95),
    max_cost_usd: maxCost,
    no_regression: gateForm.noRegression,
    baseline: gateForm.baseline.trim(),
    tags: gateForm.tags
      .split(/[,，]/)
      .map((item) => item.trim())
      .filter(Boolean),
    tag_mode: gateForm.tagMode,
    risk_veto: gateForm.riskVeto,
  };
}

async function saveGate() {
  const entry = selectedEntry.value;
  if (!entry) return;
  const gate = buildGate();
  if (!gate) return;
  gateSaving.value = true;
  try {
    const result = await putTasksetGate(projectId.value, entry.name, gate);
    applyGate(result);
    const target = tasksets.value.find((item) => item.path === entry.path);
    if (target) target.gate = result.gate;
    toast.success(result.gate ? "评测目标已保存" : "评测目标已清空");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    gateSaving.value = false;
  }
}

async function clearGate() {
  const entry = selectedEntry.value;
  if (!entry) return;
  gateSaving.value = true;
  try {
    await deleteTasksetGate(projectId.value, entry.name);
    resetGateForm();
    const target = tasksets.value.find((item) => item.path === entry.path);
    if (target) target.gate = null;
    toast.success("评测目标已清空");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    gateSaving.value = false;
  }
}

function versionSourceLabel(source: string): string {
  if (source === "save") return "保存";
  if (source === "run") return "评测";
  return source || "—";
}

function previousVersionOf(version: TasksetVersionSummary): TasksetVersionSummary | null {
  const list = versions.value?.versions ?? [];
  const index = list.findIndex((item) => item.id === version.id);
  return index >= 0 ? list[index + 1] ?? null : null;
}

async function viewVersion(version: TasksetVersionSummary) {
  const entry = selectedEntry.value;
  if (!entry) return;
  versionDetailOpen.value = true;
  versionDetailLoading.value = true;
  versionDetail.value = null;
  try {
    versionDetail.value = await getTasksetVersion(projectId.value, entry.name, version.id);
  } catch (error) {
    versionDetailOpen.value = false;
    toast.error(errorMessage(error));
  } finally {
    versionDetailLoading.value = false;
  }
}

function openCompare(fromId: string, toId: string) {
  compareFrom.value = fromId;
  compareTo.value = toId;
  compareOpen.value = true;
}

function compareWithCurrent(version: TasksetVersionSummary) {
  if (!versions.value?.file_exists || version.is_current) return;
  openCompare(version.id, "current");
}

function compareWithPrevious(version: TasksetVersionSummary) {
  const previous = previousVersionOf(version);
  if (!previous) return;
  openCompare(previous.id, version.id);
}

async function runVersion(version: TasksetVersionSummary) {
  const entry = selectedEntry.value;
  if (!entry || !selectedProject.value || !form.target) {
    toast.warning("请选择项目和接入目标");
    return;
  }
  versionStartingId.value = version.id;
  try {
    const run = await createRun({
      project_id: selectedProject.value.id,
      target: form.target,
      taskset_version_id: version.id,
    });
    store.rememberProjectTaskset(selectedProject.value.id, entry.path);
    router.push(`/runs/${run.id}`);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    versionStartingId.value = "";
  }
}

function openGenerator() {
  genProject.value = projectId.value || store.projects[0]?.id || "";
  genOverwrite.value = false;
  draft.value = null;
  genVisible.value = true;
}

async function generate() {
  if (!genProject.value) {
    toast.warning("请选择项目");
    return;
  }
  genLoading.value = true;
  try {
    draft.value = await generateTaskset(genProject.value, { mode: genMode.value, limit: genLimit.value });
    const suggested = draft.value.suggested_path.split(/[\\/]/).pop();
    if (suggested) genName.value = suggested;
    const qualityCount = draft.value.quality?.warnings.length ?? 0;
    const baseWarnings = draft.value.warnings.filter((warning) => !warning.startsWith("任务质量"));
    if (baseWarnings.length) toast.warning(baseWarnings.join("；"));
    else if (qualityCount) toast.warning(`任务质量守卫发现 ${qualityCount} 条提示，详见草稿。`);
  } catch (error) {
    draft.value = null;
    toast.error(errorMessage(error));
  } finally {
    genLoading.value = false;
  }
}

async function saveDraft() {
  if (!draft.value || !genProject.value) return;
  let name = genName.value.trim();
  if (!name) {
    toast.warning("请填写保存文件名");
    return;
  }
  if (!name.endsWith(".jsonl")) name += ".jsonl";
  saving.value = true;
  try {
    const result = await saveTaskset(genProject.value, {
      name,
      content: draft.value.jsonl,
      overwrite: genOverwrite.value,
    });
    genVisible.value = false;
    if (genProject.value !== projectId.value) {
      projectId.value = genProject.value;
      form.target = selectedProject.value?.targets[0]?.name ?? "";
    }
    toast.success(`已保存 ${result.count} 条任务`);
    await loadTasksets(result.path);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    saving.value = false;
  }
}

function openRename(entry: TasksetEntry) {
  renameTarget.value = entry;
  renameName.value = entry.name;
  renameOpen.value = true;
}

function normalizeName(raw: string): string {
  const trimmed = raw.trim();
  return trimmed.endsWith(".jsonl") ? trimmed : `${trimmed}.jsonl`;
}

async function confirmRename() {
  const target = renameTarget.value;
  if (!target) return;
  const name = normalizeName(renameName.value);
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.jsonl$/.test(name)) {
    toast.warning("任务集名称只能包含字母、数字、点、下划线或短横线");
    return;
  }
  if (name === target.name) {
    renameOpen.value = false;
    return;
  }
  renameBusy.value = true;
  try {
    const result = await renameTaskset(projectId.value, target.name, name);
    renameOpen.value = false;
    store.forgetTaskset(projectId.value, target.path);
    toast.success(`已重命名为 ${result.name}`);
    await loadTasksets(result.path);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    renameBusy.value = false;
  }
}

function openDelete(entry: TasksetEntry) {
  deleteTarget.value = entry;
  deleteOpen.value = true;
}

async function confirmDelete() {
  const target = deleteTarget.value;
  if (!target) return;
  deleteBusy.value = true;
  try {
    await deleteTaskset(projectId.value, target.name);
    deleteOpen.value = false;
    store.forgetTaskset(projectId.value, target.path);
    toast.success(`已删除 ${target.name}`);
    await loadTasksets();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    deleteBusy.value = false;
  }
}

function openLastRun() {
  const id = selectedEntry.value?.last_run?.id;
  if (id) router.push(`/runs/${id}`);
}

async function startRun() {
  const entry = selectedEntry.value;
  if (!entry || !selectedProject.value || !form.target) {
    toast.warning("请选择项目和接入目标");
    return;
  }
  starting.value = true;
  try {
    const run = await createRun({
      project_id: selectedProject.value.id,
      target: form.target,
      taskset: entry.path,
    });
    store.rememberProjectTaskset(selectedProject.value.id, entry.path);
    router.push(`/runs/${run.id}`);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    starting.value = false;
  }
}

function displayName(name: string): string {
  return name.replace(/\.jsonl$/i, "");
}

function summaryPassRate(summary: RunSummary | undefined): number | null {
  const total = summary?.total ?? 0;
  if (!total) return null;
  return (summary?.passed ?? 0) / total;
}

function toneFor(status: string, rate: number | null): ChipTone {
  if (status === "error") return "danger";
  if (status === "cancelled") return "secondary";
  if (status !== "finished") return "info";
  if (rate === null) return "secondary";
  if (rate >= 0.9) return "success";
  if (rate >= 0.6) return "warning";
  return "danger";
}

function percent(rate: number | null): string {
  return rate === null ? "未运行" : `${Math.round(rate * 100)}%`;
}

function lastRunLabel(last: TasksetLastRun | null | undefined): string {
  if (!last) return "未运行";
  if (last.status === "finished") return `${percent(last.pass_rate)} 通过`;
  return STATUS_LABELS[last.status] ?? last.status;
}

function lastRunTone(last: TasksetLastRun | null | undefined): ChipTone {
  if (!last) return "secondary";
  return toneFor(last.status, last.pass_rate);
}

function runLabel(run: Run): string {
  if (run.status === "finished") return `${percent(summaryPassRate(run.summary))} 通过`;
  return STATUS_LABELS[run.status] ?? run.status;
}

function runTone(run: Run): ChipTone {
  return toneFor(run.status, summaryPassRate(run.summary));
}

function assertionSummary(task: Record<string, unknown>): string {
  const keys = [
    "expected_contains",
    "forbidden_contains",
    "expected_regex",
    "expected_trace_events",
    "expected_artifacts",
    "expected_json",
    "max_duration_ms",
    "max_tool_calls",
    "max_prompt_chars",
    "turns",
  ];
  const hits = keys.filter((key) => task[key] !== undefined);
  return hits.length ? hits.join(" · ") : "—";
}

function inputPreview(task: Record<string, unknown>): string {
  if (Array.isArray(task.turns)) return task.turns.map((item) => String(item)).join(" → ");
  return String(task.input ?? "");
}

const QUALITY_CODE_LABELS: Record<string, string> = {
  unknown_scenario: "未知场景",
  ungrounded_literal: "无出处字面量",
  no_behavior_assertion: "缺少行为断言",
  efficiency_only: "仅效率断言",
  duplicate_task: "近重复（已丢弃）",
  confirmation_weak: "确认任务偏弱",
  multi_turn_no_dependency: "多轮无衔接",
  boundary_weak: "边界任务偏弱",
  empty_after_clean: "清洗后为空",
};

const qualityCodes = computed(() => {
  const warnings = draft.value?.quality?.warnings ?? [];
  const groups = new Map<string, { code: string; label: string; count: number; detail: string }>();
  for (const item of warnings) {
    const group = groups.get(item.code) ?? {
      code: item.code,
      label: QUALITY_CODE_LABELS[item.code] ?? item.code,
      count: 0,
      detail: "",
    };
    group.count += 1;
    group.detail += `${group.detail ? "；" : ""}${item.task_id}：${item.message}`;
    groups.set(item.code, group);
  }
  return [...groups.values()];
});

const qualityScore = computed(() => {
  const score = draft.value?.quality?.score;
  return typeof score === "number" ? `${Math.round(score * 100)}%` : "—";
});
</script>

<template>
  <AppPageHeader
    title="任务集"
    subtitle="按项目维护任务集：左侧切换，右侧查看任务、最近运行，并直接开始评测。"
  >
    <template #actions>
      <VaButton class="ease-btn-primary" :disabled="!store.projects.length" @click="openGenerator">
        <AppIcon name="plus" :size="16" />
        生成任务集
      </VaButton>
    </template>
  </AppPageHeader>

  <div v-if="!store.projects.length" class="panel">
    <LoadErrorState
      v-if="projectsError"
      :message="projectsError"
      title="项目列表加载失败"
      :loading="store.loading"
      @retry="retryProjects"
    />
    <AppEmptyState
      v-else
      icon="projects"
      title="还没有接入项目"
      description="任务集按项目归档，请先在「项目」页接入一个本地 agent 项目。"
    >
      <template #actions>
        <VaButton class="ease-btn-primary" @click="router.push('/projects')">去接入项目</VaButton>
      </template>
    </AppEmptyState>
  </div>

  <div v-else class="panel taskset-shell">
    <div class="taskset-toolbar">
      <label class="field field--project">
        <span class="field__label">项目</span>
        <VaSelect
          v-model="projectId"
          :options="store.projects"
          text-by="name"
          value-by="id"
          placeholder="选择项目"
          @update:model-value="onProjectChange"
        />
      </label>
      <div class="toolbar-actions">
        <VaButton
          preset="secondary"
          class="ease-btn-outline"
          :loading="listLoading"
          :disabled="!projectId"
          @click="loadTasksets()"
        >
          <AppIcon name="refresh" :size="16" />
          刷新
        </VaButton>
      </div>
    </div>

    <VaInnerLoading :loading="listLoading">
      <div class="taskset-layout">
        <aside class="taskset-list" aria-label="任务集列表">
          <VaInput v-model="listQuery" placeholder="搜索任务集" clearable class="list-search" />
          <p v-if="!tasksets.length" class="list-hint muted">这个项目还没有任务集</p>
          <p v-else-if="!filteredTasksets.length" class="list-hint muted">没有匹配的任务集</p>
          <div class="taskset-items">
            <button
              v-for="entry in filteredTasksets"
              :key="entry.path"
              type="button"
              class="taskset-item"
              :class="{ 'taskset-item--active': entry.path === selectedPath }"
              @click="selectTaskset(entry.path)"
            >
              <span class="item-name mono" :title="entry.name">{{ displayName(entry.name) }}</span>
              <span class="item-meta">
                <span>{{ entry.count }} 条</span>
                <StatusChip v-if="entry.gate" label="有目标" tone="info" />
                <StatusChip :label="lastRunLabel(entry.last_run)" :tone="lastRunTone(entry.last_run)" />
                <span class="item-time">{{ formatDateShort(entry.updated_at) }}</span>
              </span>
            </button>
          </div>
        </aside>

        <section class="taskset-detail">
          <template v-if="selectedEntry">
            <header class="detail-head">
              <div class="detail-heading">
                <h2 class="detail-title mono" :title="selectedEntry.name">
                  {{ displayName(selectedEntry.name) }}
                </h2>
                <div class="meta-row">
                  <span>{{ selectedEntry.count }} 条任务</span>
                  <span v-if="selectedEntry.run_count">已运行 {{ selectedEntry.run_count }} 次</span>
                  <span>更新于 {{ formatDateTime(selectedEntry.updated_at) }}</span>
                  <StatusChip v-if="versionBadge" :label="versionBadge.label" :tone="versionBadge.tone" />
                </div>
              </div>
              <div class="detail-actions">
                <VaButton preset="plain" class="ease-btn-text" @click="openRename(selectedEntry)">
                  重命名
                </VaButton>
                <VaButton
                  preset="plain"
                  class="ease-btn-text ease-btn-danger"
                  @click="openDelete(selectedEntry)"
                >
                  删除
                </VaButton>
              </div>
            </header>

            <div class="run-bar">
              <label class="field run-target">
                <span class="field__label">接入目标</span>
                <VaSelect
                  v-model="form.target"
                  :options="selectedProject?.targets ?? []"
                  text-by="name"
                  value-by="name"
                  placeholder="选择 target"
                  :disabled="!selectedProject"
                />
              </label>
              <VaButton
                class="ease-btn-primary"
                :loading="starting"
                :disabled="!preview?.count || !form.target || previewLoading"
                @click="startRun"
              >
                <AppIcon name="play" :size="16" />
                开始评测
              </VaButton>
              <VaButton
                v-if="selectedEntry.last_run"
                preset="secondary"
                class="ease-btn-outline"
                @click="openLastRun"
              >
                查看最近运行
              </VaButton>
            </div>

            <section class="detail-section">
              <div class="section-head">
                <h3 class="section-title">
                  评测目标 / CI 门禁
                  <span class="muted">{{ gateConfigured ? "已设置" : "未设置" }}</span>
                </h3>
                <span class="muted section-meta">每次评测后自动给出 PASS / FAIL</span>
              </div>
              <VaAlert v-if="gateError" color="danger" border="left" :title="gateError" class="block-gap" />
              <VaInnerLoading :loading="gateLoading">
                <p v-if="!gateConfigured" class="muted gate-hint">
                  未设置目标：仍可手动评测，运行结果不产生门禁判决。
                </p>
                <div class="gate-grid">
                  <label class="field">
                    <span class="field__label">最低通过率</span>
                    <VaInput v-model="gateForm.minPassRate" placeholder="例如 0.9" clearable />
                  </label>
                  <label class="field">
                    <span class="field__label">最低平均分</span>
                    <VaInput v-model="gateForm.minScore" placeholder="例如 0.75" clearable />
                  </label>
                  <label class="field">
                    <span class="field__label">p95 耗时上限 (ms)</span>
                    <VaInput v-model="gateForm.maxP95Ms" placeholder="例如 8000" clearable />
                  </label>
                  <label class="field">
                    <span class="field__label">成本上限 (USD)</span>
                    <VaInput v-model="gateForm.maxCostUsd" placeholder="例如 0.05" clearable />
                  </label>
                  <label class="field">
                    <span class="field__label">只检查这些标签（逗号分隔）</span>
                    <VaInput v-model="gateForm.tags" placeholder="例如 regression, core" clearable />
                  </label>
                  <label class="field">
                    <span class="field__label">标签匹配方式</span>
                    <VaSelect
                      v-model="gateForm.tagMode"
                      :options="[
                        { text: '命中任一（any）', value: 'any' },
                        { text: '全部命中（all）', value: 'all' },
                      ]"
                    />
                  </label>
                  <label class="field">
                    <span class="field__label">对比基线（留空取上次运行）</span>
                    <VaInput v-model="gateForm.baseline" placeholder="baseline.json" clearable />
                  </label>
                  <div class="gate-checks">
                    <VaCheckbox v-model="gateForm.noRegression" label="无回归（对比基线）" />
                    <VaCheckbox v-model="gateForm.riskVeto" label="风险否决（安全维度失败直接 FAIL）" />
                  </div>
                </div>
                <div class="gate-actions">
                  <VaButton class="ease-btn-primary" :loading="gateSaving" @click="saveGate">
                    保存目标
                  </VaButton>
                  <VaButton
                    preset="secondary"
                    class="ease-btn-outline"
                    :disabled="gateSaving || !gateConfigured"
                    @click="clearGate"
                  >
                    清空目标
                  </VaButton>
                </div>
              </VaInnerLoading>
            </section>

            <section class="detail-section">
              <div class="section-head">
                <h3 class="section-title">
                  版本历史
                  <span class="muted">{{ versions?.version_count ?? 0 }} 个快照</span>
                </h3>
                <span class="muted section-meta">评测绑定快照，之后改文件不影响历史</span>
              </div>
              <VaInnerLoading :loading="versionsLoading">
                <div v-if="versions?.versions.length" class="version-list">
                  <div v-for="version in versions.versions" :key="version.id" class="version-row">
                    <div class="version-main">
                      <span class="version-badge mono">v{{ version.version }}</span>
                      <span class="version-meta">{{ version.task_count }} 条任务</span>
                      <span class="version-meta">
                        {{ versionSourceLabel(version.source) }} · {{ formatDateTime(version.created_at) }}
                      </span>
                      <StatusChip v-if="version.is_current" label="当前文件" tone="success" />
                      <span class="mono version-hash" :title="version.content_hash">
                        {{ version.content_hash.slice(0, 8) }}
                      </span>
                      <span class="version-meta">
                        {{ version.run_count ? `运行 ${version.run_count} 次` : "未运行" }}
                      </span>
                    </div>
                    <div class="version-actions">
                      <VaButton preset="plain" class="ease-btn-text" @click="viewVersion(version)">
                        查看任务
                      </VaButton>
                      <VaButton
                        preset="plain"
                        class="ease-btn-text"
                        :disabled="!versions.file_exists || version.is_current"
                        @click="compareWithCurrent(version)"
                      >
                        与当前对比
                      </VaButton>
                      <VaButton
                        preset="plain"
                        class="ease-btn-text"
                        :disabled="!previousVersionOf(version)"
                        @click="compareWithPrevious(version)"
                      >
                        与上一版对比
                      </VaButton>
                      <VaButton
                        class="ease-btn-primary"
                        size="small"
                        :loading="versionStartingId === version.id"
                        :disabled="!form.target || Boolean(versionStartingId)"
                        @click="runVersion(version)"
                      >
                        用此版本评测
                      </VaButton>
                    </div>
                  </div>
                </div>
                <p v-else-if="!versionsLoading" class="muted">
                  还没有快照：开始一次评测或保存任务集后会自动生成。
                </p>
              </VaInnerLoading>
            </section>

            <section class="detail-section">
              <div class="section-head">
                <h3 class="section-title">
                  任务清单
                  <span class="muted">
                    ({{ filteredTasks.length }}/{{ preview?.count ?? selectedEntry.count }})
                  </span>
                </h3>
                <VaInput
                  v-model="taskQuery"
                  placeholder="搜索 ID 或输入"
                  clearable
                  class="section-search"
                />
              </div>

              <VaAlert
                v-if="preview?.errors.length"
                color="danger"
                border="left"
                :title="`${preview.errors.length} 行解析失败`"
                class="block-gap"
              >
                <div v-for="item in preview.errors" :key="item.line" class="mono">
                  第 {{ item.line }} 行：{{ item.error }}
                </div>
              </VaAlert>

              <VaInnerLoading :loading="previewLoading">
                <div v-if="filteredTasks.length" class="table-wrap task-table-wrap">
                  <VaDataTable class="ease-table" :items="filteredTasks" :columns="taskColumns" hoverable>
                    <template #cell(id)="{ rowData }">
                      <span class="mono">{{ rowData.id ?? "unnamed" }}</span>
                    </template>
                    <template #cell(input)="{ rowData }">
                      <div>{{ inputPreview(rowData) }}</div>
                      <div class="cell-sub mono">{{ assertionSummary(rowData) }}</div>
                    </template>
                    <template #cell(assertions)="{ rowData }">
                      <span class="mono muted">{{ assertionSummary(rowData) }}</span>
                    </template>
                  </VaDataTable>
                </div>
                <p v-else-if="!previewLoading" class="muted">
                  {{ taskQuery ? "没有匹配的任务。" : "这个任务集没有可解析的任务。" }}
                </p>
              </VaInnerLoading>
            </section>

            <section class="detail-section">
              <div class="section-head">
                <h3 class="section-title">最近运行</h3>
                <span class="muted section-meta">{{ recentRuns.length }} 条</span>
              </div>
              <VaInnerLoading :loading="runsLoading">
                <div v-if="recentRuns.length" class="run-list">
                  <button
                    v-for="run in recentRuns"
                    :key="run.id"
                    type="button"
                    class="run-row"
                    :title="`打开 ${run.id}`"
                    @click="router.push(`/runs/${run.id}`)"
                  >
                    <span class="run-time">{{ formatDateTime(run.created_at) }}</span>
                    <span class="mono run-id">{{ run.id }}</span>
                    <StatusChip :label="runLabel(run)" :tone="runTone(run)" />
                  </button>
                </div>
                <p v-else-if="!runsLoading" class="muted">这个任务集还没有运行记录。</p>
              </VaInnerLoading>
            </section>
          </template>

          <AppEmptyState
            v-else-if="!tasksets.length"
            icon="tasksets"
            title="这个项目还没有任务集"
            description="生成一份任务集，或把已有任务集保存到该项目后，就能在这里选择并复用。"
          >
            <template #actions>
              <VaButton class="ease-btn-primary" @click="openGenerator">
                <AppIcon name="plus" :size="16" />
                生成任务集
              </VaButton>
            </template>
          </AppEmptyState>

          <AppEmptyState
            v-else
            icon="tasksets"
            title="选择一个任务集"
            description="从左侧选择一个任务集，查看任务清单和最近运行。"
          />
        </section>
      </div>
    </VaInnerLoading>
  </div>

  <VaModal v-model="genVisible" title="为项目生成任务集" size="large" close-button hide-default-actions>
    <div class="gen-head">
      <label class="field">
        <span class="field__label">项目</span>
        <VaSelect
          v-model="genProject"
          :options="store.projects"
          text-by="name"
          value-by="id"
          placeholder="选择项目"
        />
      </label>
      <label class="field">
        <span class="field__label">生成模式</span>
        <VaSelect v-model="genMode" :options="modeOptions" text-by="text" value-by="value" />
      </label>
      <label class="field field--limit">
        <span class="field__label">任务数上限</span>
        <VaCounter v-model="genLimit" :min="1" :max="100" manual-input />
      </label>
    </div>

    <VaAlert
      v-if="genMode !== 'rules'"
      color="warning"
      border="left"
      title="LLM 模式会把项目的 prompt / 技能 / README 片段及由它们派生的能力目录（工具名、场景名、会话能力）发送到外部 API，仅在你明确同意时使用。"
      class="block-gap"
    />

    <div class="gen-actions">
      <VaButton class="ease-btn-primary" :loading="genLoading" @click="generate">生成草稿</VaButton>
    </div>

    <div v-if="draft" class="draft">
      <VaAlert
        v-for="(warning, index) in draft.warnings"
        :key="index"
        color="warning"
        border="left"
        :title="warning"
        class="block-gap-sm"
      />
      <section v-if="draft.quality" class="quality" aria-label="任务质量">
        <div class="quality__head">
          <span class="quality__title">任务质量</span>
          <span
            class="quality-chip"
            :class="draft.quality.warnings.length ? 'quality-chip--warning' : 'quality-chip--ok'"
          >
            得分 {{ qualityScore }}
          </span>
          <span v-if="draft.quality.errors" class="quality-chip quality-chip--error">
            {{ draft.quality.errors }} 个错误
          </span>
          <span v-if="draft.quality.dropped.length" class="quality-chip quality-chip--warning">
            丢弃 {{ draft.quality.dropped.length }} 条（{{ draft.quality.dropped.join("、") }}）
          </span>
          <span class="quality__hint muted">黄底 = 建议修复，不阻断保存</span>
        </div>
        <div v-if="qualityCodes.length" class="quality__chips">
          <span
            v-for="item in qualityCodes"
            :key="item.code"
            class="quality-chip quality-chip--warning"
            :title="item.detail"
          >
            {{ item.label }} ×{{ item.count }}
          </span>
        </div>
      </section>
      <section v-if="draft.coverage" class="coverage" aria-label="能力覆盖">
        <div class="coverage__head">
          <span class="coverage__title">能力覆盖</span>
          <span class="coverage__hint muted">灰底 = 本任务集还没有覆盖</span>
          <span v-if="draft.coverage.source === 'guessed'" class="coverage__hint muted">
            目录来自 README 推断，建议在 project.yaml 的 capabilities 手工确认
          </span>
        </div>
        <div class="coverage__chips">
          <span
            v-for="agent in draft.coverage.agents"
            :key="`agent-${agent.name}`"
            class="coverage-chip"
            :class="{ 'coverage-chip--missing': !agent.covered }"
            :title="
              agent.source === 'guessed'
                ? `${agent.name}（README 推断）未被任务覆盖时仅供参考`
                : agent.covered
                  ? `${agent.name}：${agent.count} 条任务`
                  : `${agent.name} 未被任何任务覆盖`
            "
          >
            {{ agent.name }}
            <span v-if="agent.scenarios.length" class="coverage-chip__sub">{{ agent.scenarios.join(" / ") }}</span>
            <span v-if="agent.source === 'guessed'" class="coverage-chip__tag">推断</span>
          </span>
          <span
            v-for="axis in draft.coverage.axes"
            :key="`axis-${axis.axis}`"
            class="coverage-chip"
            :class="{ 'coverage-chip--missing': !axis.covered }"
            :title="axis.covered ? `${axis.label}：${axis.count} 条任务` : `${axis.label} 未被任何任务覆盖`"
          >
            {{ axis.label }}
          </span>
        </div>
      </section>
      <section v-else class="coverage coverage--empty" aria-label="能力覆盖">
        <div class="coverage__head">
          <span class="coverage__title">能力覆盖</span>
          <span class="coverage__hint muted">
            {{
              draft.llm_used
                ? "能力目录为空：补充 capabilities（或给技能文件加 frontmatter）后可生成覆盖报告"
                : "规则模式不生成覆盖报告；LLM 生成模式按能力目录统计覆盖率"
            }}
          </span>
        </div>
      </section>
      <p class="muted">
        模式 {{ draft.mode }} · LLM {{ draft.llm_used ? "已使用" : "未使用" }} · {{ draft.count }} 条任务；可直接编辑 JSONL 再保存
      </p>
      <div class="table-wrap">
        <VaDataTable class="ease-table" :items="draft.tasks" :columns="taskColumns">
          <template #cell(id)="{ rowData }">
            <span class="mono">{{ rowData.id ?? "unnamed" }}</span>
          </template>
          <template #cell(input)="{ rowData }">{{ inputPreview(rowData) }}</template>
          <template #cell(assertions)="{ rowData }">
            <span class="mono muted">{{ assertionSummary(rowData) }}</span>
          </template>
        </VaDataTable>
      </div>
      <label class="field draft-field">
        <span class="field__label">JSONL 内容</span>
        <textarea v-model="draft.jsonl" rows="8" class="ease-textarea mono" />
      </label>
      <label class="field">
        <span class="field__label">保存文件名</span>
        <VaInput v-model="genName" placeholder="generated.jsonl" />
      </label>
      <VaCheckbox v-model="genOverwrite" label="同名覆盖（项目里已有同名任务集时替换它）" class="overwrite-check" />
    </div>

    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="genVisible = false">取消</VaButton>
        <VaButton
          class="ease-btn-primary"
          :loading="saving"
          :disabled="!draft"
          @click="saveDraft"
        >
          保存并载入
        </VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="renameOpen" title="重命名任务集" close-button hide-default-actions>
    <p class="muted modal-note">
      当前：<span class="mono">{{ renameTarget?.name }}</span>。历史评测记录会同步指向新文件名。
    </p>
    <label class="field">
      <span class="field__label">新文件名</span>
      <VaInput v-model="renameName" placeholder="taskset.jsonl" @keyup.enter="confirmRename" />
    </label>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="renameBusy" @click="renameOpen = false">
          取消
        </VaButton>
        <VaButton class="ease-btn-primary" :loading="renameBusy" @click="confirmRename">确认重命名</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="deleteOpen" title="删除任务集" close-button hide-default-actions>
    <VaAlert color="danger" border="left" title="会删除任务集文件" class="block-gap">
      <span class="mono">{{ deleteTarget?.name }}</span> 会从该项目任务集库中移除。已有评测运行记录不受影响。
    </VaAlert>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="deleteBusy" @click="deleteOpen = false">
          取消
        </VaButton>
        <VaButton class="ease-btn-primary" :loading="deleteBusy" @click="confirmDelete">确认删除</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal
    v-model="versionDetailOpen"
    :title="versionDetail ? `版本快照 v${versionDetail.version}` : '版本快照'"
    size="large"
    close-button
    hide-default-actions
  >
    <VaInnerLoading :loading="versionDetailLoading">
      <template v-if="versionDetail">
        <div class="meta-row version-detail-meta">
          <span class="mono">{{ versionDetail.taskset_name }}</span>
          <span>{{ versionDetail.task_count }} 条任务</span>
          <span>{{ versionSourceLabel(versionDetail.source) }} · {{ formatDateTime(versionDetail.created_at) }}</span>
          <span class="mono">{{ versionDetail.content_hash.slice(0, 12) }}</span>
        </div>
        <VaAlert
          v-if="versionDetail.errors.length"
          color="danger"
          border="left"
          :title="`${versionDetail.errors.length} 行解析失败`"
          class="block-gap"
        >
          <div v-for="item in versionDetail.errors" :key="item.line" class="mono">
            第 {{ item.line }} 行：{{ item.error }}
          </div>
        </VaAlert>
        <div v-if="versionDetail.tasks.length" class="table-wrap task-table-wrap">
          <VaDataTable class="ease-table" :items="versionDetail.tasks" :columns="taskColumns" hoverable>
            <template #cell(id)="{ rowData }">
              <span class="mono">{{ rowData.id ?? "unnamed" }}</span>
            </template>
            <template #cell(input)="{ rowData }">
              <div>{{ inputPreview(rowData) }}</div>
              <div class="cell-sub mono">{{ assertionSummary(rowData) }}</div>
            </template>
            <template #cell(assertions)="{ rowData }">
              <span class="mono muted">{{ assertionSummary(rowData) }}</span>
            </template>
          </VaDataTable>
        </div>
        <p v-else class="muted">这个快照没有可解析的任务。</p>
      </template>
    </VaInnerLoading>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="versionDetailOpen = false">
          关闭
        </VaButton>
      </div>
    </template>
  </VaModal>

  <TasksetCompareDialog
    v-model:visible="compareOpen"
    :project-id="projectId"
    :taskset-name="selectedEntry?.name ?? ''"
    :from-id="compareFrom"
    :to-id="compareTo"
  />
</template>

<style scoped>
.field {
  display: block;
}

.taskset-shell {
  padding: 0;
  overflow: hidden;
}

.taskset-toolbar {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  padding: 20px 24px;
  border-bottom: 1px solid var(--ease-line);
}

.field--project {
  flex: 1;
  max-width: 420px;
}

.toolbar-actions {
  display: flex;
  gap: 8px;
}

.taskset-layout {
  display: grid;
  grid-template-columns: 290px minmax(0, 1fr);
  min-height: 520px;
}

.taskset-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  padding: 16px;
  border-right: 1px solid var(--ease-line);
  background: var(--ease-surface-alt);
}

.list-search {
  margin-bottom: 6px;
}

.list-hint {
  margin: 8px 4px;
  font-size: 13px;
}

.taskset-items {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.taskset-item {
  display: block;
  width: 100%;
  padding: 12px;
  border: 1px solid transparent;
  border-radius: var(--ease-radius-md);
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
}

.taskset-item:hover {
  background: var(--ease-hover);
}

.taskset-item--active {
  background: var(--ease-surface);
  border-color: var(--ease-line-strong);
  box-shadow: var(--ease-shadow);
}

.item-name {
  display: block;
  overflow: hidden;
  color: var(--ease-ink);
  font-size: 14px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.item-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  color: var(--ease-muted);
  font-size: 12px;
}

.item-time {
  margin-left: auto;
}

.taskset-detail {
  min-width: 0;
  padding: 24px;
}

.detail-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.detail-heading {
  min-width: 0;
}

.detail-title {
  margin: 0;
  color: var(--ease-ink);
  font-size: 22px;
  font-weight: 600;
  word-break: break-all;
}

.meta-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-top: 8px;
  color: var(--ease-muted);
  font-size: 13px;
}

.detail-actions {
  display: flex;
  flex: none;
  gap: 4px;
}

.run-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 12px;
  margin-top: 20px;
  padding: 16px;
  border-radius: var(--ease-radius-md);
  background: var(--ease-surface-alt);
}

.run-target {
  flex: 1;
  max-width: 360px;
}

.gate-hint {
  margin: 0 0 10px;
  font-size: 13px;
}

.gate-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 12px 16px;
}

.gate-checks {
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  gap: 6px;
  padding-bottom: 4px;
}

.gate-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 14px;
}

.version-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.version-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border-radius: var(--ease-radius-sm);
}

.version-row:hover {
  background: var(--ease-hover);
}

.version-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  min-width: 0;
  font-size: 13px;
}

.version-badge {
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--ease-surface-alt);
  color: var(--ease-ink);
  font-size: 12px;
  font-weight: 600;
}

.version-meta {
  color: var(--ease-muted);
}

.version-hash {
  color: var(--ease-muted);
  font-size: 12px;
}

.version-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}

.version-detail-meta {
  margin: 0 0 14px;
}

.detail-section {
  margin-top: 24px;
  padding-top: 20px;
  border-top: 1px solid var(--ease-line);
}

.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.section-title {
  margin: 0;
  color: var(--ease-ink);
  font-size: 15px;
  font-weight: 600;
}

.section-meta {
  font-size: 12px;
}

.section-search {
  max-width: 240px;
}

.task-table-wrap {
  max-width: 100%;
  max-height: 420px;
  overflow: auto;
}

.cell-sub {
  display: none;
  margin-top: 4px;
  color: var(--ease-muted);
  font-size: 12px;
}

.run-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.run-row {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding: 10px 12px;
  border: 0;
  border-radius: var(--ease-radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.run-row:hover {
  background: var(--ease-hover);
}

.run-time {
  color: var(--ease-muted);
  white-space: nowrap;
}

.run-id {
  overflow: hidden;
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gen-head {
  display: grid;
  grid-template-columns: minmax(180px, 2fr) minmax(180px, 2fr) minmax(140px, 1fr);
  gap: 12px;
  align-items: end;
  margin-bottom: 16px;
}

.gen-actions {
  margin-top: 8px;
}

.draft {
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px solid var(--ease-line);
}

.coverage {
  margin: 12px 0;
}

.coverage__head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
  margin-bottom: 8px;
}

.coverage__title {
  font-size: 13px;
  font-weight: 500;
}

.coverage__hint {
  font-size: 12px;
}

.coverage__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.coverage-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px;
  border-radius: var(--ease-radius-pill);
  background: var(--ease-success-soft);
  color: var(--ease-success-ink);
  font-size: 12px;
  line-height: 18px;
}

.coverage-chip--missing {
  background: var(--ease-surface-alt);
  color: var(--ease-muted);
}

.coverage-chip__sub {
  opacity: 0.75;
}

.coverage-chip__tag {
  border: 1px solid currentColor;
  border-radius: var(--ease-radius-pill);
  padding: 0 5px;
  font-size: 11px;
  line-height: 16px;
  opacity: 0.75;
}

.coverage--empty .coverage__hint {
  line-height: 18px;
}

.quality {
  margin: 12px 0;
}

.quality__head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}

.quality__title {
  font-size: 13px;
  font-weight: 500;
}

.quality__hint {
  font-size: 12px;
}

.quality__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.quality-chip {
  display: inline-flex;
  align-items: center;
  padding: 4px 8px;
  border-radius: var(--ease-radius-pill);
  background: var(--ease-surface-alt);
  color: var(--ease-muted);
  font-size: 12px;
  line-height: 18px;
}

.quality-chip--ok {
  background: var(--ease-success-soft);
  color: var(--ease-success-ink);
}

.quality-chip--warning {
  background: var(--ease-warning-soft);
  color: var(--ease-warning-ink);
}

.quality-chip--error {
  background: var(--ease-danger-soft);
  color: var(--ease-danger-ink);
}

.draft-field {
  margin: 12px 0;
}

.overwrite-check {
  margin-top: 12px;
}

.modal-note {
  margin: 0 0 16px;
  font-size: 14px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

@media (max-width: 960px) {
  .taskset-layout {
    grid-template-columns: 1fr;
  }

  .taskset-list {
    border-right: 0;
    border-bottom: 1px solid var(--ease-line);
  }

  .taskset-items {
    flex-direction: row;
    gap: 8px;
    overflow-x: auto;
    padding-bottom: 4px;
  }

  .taskset-item {
    flex: 0 0 auto;
    width: 260px;
  }
}

@media (max-width: 767px) {
  .taskset-toolbar {
    flex-direction: column;
    align-items: stretch;
  }

  .field--project {
    max-width: none;
  }

  .taskset-detail {
    padding: 16px;
  }

  .detail-head {
    flex-direction: column;
  }

  .run-target {
    max-width: none;
  }

  .section-head {
    flex-direction: column;
    align-items: stretch;
  }

  .version-row {
    align-items: flex-start;
    flex-direction: column;
  }

  .version-actions {
    width: 100%;
  }

  .section-search {
    max-width: none;
  }

  .task-table-wrap :deep(.va-data-table__table thead th:nth-child(3)),
  .task-table-wrap :deep(.va-data-table__table tbody td:nth-child(3)) {
    display: none;
  }

  .task-table-wrap :deep(.va-data-table__table) {
    width: 100%;
    min-width: 0;
    table-layout: fixed;
    white-space: normal;
  }

  .task-table-wrap :deep(.va-data-table__table tbody td) {
    overflow-wrap: anywhere;
  }

  .cell-sub {
    display: block;
    word-break: break-word;
  }

  .run-row {
    grid-template-columns: minmax(0, 1fr) auto;
  }

  .run-time {
    grid-column: 1 / -1;
  }

  .gen-head {
    grid-template-columns: 1fr;
  }
}
</style>
