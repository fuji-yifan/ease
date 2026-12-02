<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";

import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  cancelRun,
  createRun,
  errorMessage,
  getProject,
  getReport,
  getRun,
  getRunAttribution,
  listEvents,
  streamEvents,
} from "../api";
import type { AttributionRun, GateResult, Report, Run, RunEvent, TaskResult } from "../types";

const props = defineProps<{ id: string }>();
const router = useRouter();
const toast = useAppToast();

const run = ref<Run | null>(null);
const tasksetFileName = computed(() => {
  const path = run.value?.taskset_path ?? "";
  if (!path) return "";
  return path.split(/[\\/]/).pop() || path;
});
const events = ref<RunEvent[]>([]);
const report = ref<Report | null>(null);
const reportError = ref("");
const loading = ref(true);
const reportOpen = ref(false);
const confirmOpen = ref(false);
const rerunLoading = ref(false);
const attribution = ref<AttributionRun | null>(null);
const attributionFilter = ref("all");

const eventListRef = ref<HTMLElement | null>(null);
// Stay pinned to the newest event unless the user scrolls up to read history.
const stickToBottom = ref(true);
const unseenEvents = ref(0);
const totalTasks = ref<number | null>(null);

// The results table mirrors the event list: pinned to the newest row while a
// run streams in, with a jump button once the user scrolls up.
const resultsTableRef = ref<{ $el?: HTMLElement } | null>(null);
const stickToResults = ref(true);
const unseenResults = ref(0);

type Tone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

interface TaskRow {
  id: string;
  state: "running" | "done";
  passed: boolean;
  skipped: boolean;
  score: number;
  duration_ms: number;
  reason: string;
  attribution: string;
  vetoed: boolean;
  flaky: boolean;
  trialText: string;
}

let timer: number | undefined;
let source: EventSource | undefined;

const terminal = computed(() => !!run.value && ["finished", "error", "cancelled"].includes(run.value.status));

const statusMeta = computed<{ label: string; tone: Tone }>(() => {
  const map: Record<string, { label: string; tone: Tone }> = {
    queued: { label: "排队中", tone: "info" },
    preparing: { label: "准备中", tone: "warning" },
    running: { label: "评测中", tone: "warning" },
    finished: { label: "已完成", tone: "success" },
    error: { label: "出错", tone: "danger" },
    cancelled: { label: "已取消", tone: "secondary" },
  };
  return map[run.value?.status ?? "queued"] ?? { label: run.value?.status ?? "-", tone: "info" };
});

// While a run is in flight there is no report yet, so results and counters are
// derived from the SSE event stream: task_started adds a "进行中" row and
// task_done replaces it with the outcome.
const liveTasks = computed<TaskRow[]>(() => {
  const rows = new Map<string, TaskRow>();
  for (const event of events.value) {
    const taskId = String(event.payload.task_id ?? "");
    if (!taskId) continue;
    if (event.type === "task_started") {
      if (!rows.has(taskId)) {
        rows.set(taskId, {
          id: taskId,
          state: "running",
          passed: false,
          skipped: false,
          score: 0,
          duration_ms: 0,
          reason: "",
          attribution: "",
          vetoed: false,
          flaky: false,
          trialText: "",
        });
      }
    } else if (event.type === "task_done") {
      const status = String(event.payload.status ?? "");
      const failedChecks = Array.isArray(event.payload.failed_checks)
        ? event.payload.failed_checks.map(String).filter(Boolean).join(", ")
        : "";
      const trials = Array.isArray(event.payload.trials) ? event.payload.trials : [];
      rows.set(taskId, {
        id: taskId,
        state: "done",
        passed: status === "passed",
        skipped: status === "skipped",
        score: Number(event.payload.score ?? 0),
        duration_ms: Number(event.payload.duration_ms ?? 0),
        reason: status === "skipped" ? String(event.payload.skip_reason ?? "") : failedChecks,
        attribution: typeof event.payload.attribution === "string" ? event.payload.attribution : "",
        vetoed: Boolean(event.payload.vetoed),
        flaky: Boolean(event.payload.flaky),
        trialText: trialText(trials),
      });
    }
  }
  return [...rows.values()];
});

const liveSummary = computed(() => {
  const done = liveTasks.value.filter((row) => row.state === "done");
  const scored = done.filter((row) => !row.skipped);
  return {
    done: done.length,
    running: liveTasks.value.filter((row) => row.state === "running").length,
    passed: done.filter((row) => row.passed).length,
    failed: done.filter((row) => !row.passed && !row.skipped).length,
    skipped: done.filter((row) => row.skipped).length,
    flaky: done.filter((row) => row.flaky).length,
    avg: scored.length ? scored.reduce((sum, row) => sum + row.score, 0) / scored.length : null,
  };
});

const taskRows = computed<TaskRow[]>(() => {
  const tasks = report.value?.tasks;
  if (!tasks) return liveTasks.value;
  return Object.entries(tasks).map(([id, result]) => ({
    id,
    state: "done" as const,
    passed: result.passed,
    skipped: result.skipped,
    score: result.score,
    duration_ms: result.duration_ms,
    reason: result.skipped ? result.skip_reason : failedChecks(result),
    attribution: attributionFor(id, result),
    vetoed: (result.score_report?.vetoes?.length ?? 0) > 0,
    flaky: result.flaky === true,
    trialText: trialText(result.trials ?? []),
  }));
});

// Older reports were written before attribution existed; the API recomputes it
// on demand, so fall back to that snapshot when the task carries none.
function attributionFor(id: string, result?: TaskResult): string {
  const inline = result?.attribution?.category;
  if (inline !== undefined) return inline;
  return attribution.value?.tasks?.[id]?.category ?? "";
}

const CATEGORY_LABELS: Record<string, string> = {
  dataset: "数据",
  rubric: "Rubric",
  model: "模型",
  chain: "执行链",
  target_capability: "目标能力",
  unknown: "未知",
};

function categoryLabel(category: string): string {
  return CATEGORY_LABELS[category] ?? category;
}

const attributionFilters = computed(() => {
  const counts: Record<string, number> = {};
  for (const row of taskRows.value) {
    if (!row.attribution) continue;
    counts[row.attribution] = (counts[row.attribution] ?? 0) + 1;
  }
  return [
    { key: "all", label: "全部", count: taskRows.value.length },
    ...Object.entries(counts).map(([key, count]) => ({ key, label: categoryLabel(key), count })),
  ];
});

// The selected category can disappear between runs / filters; treat a stale
// key as "all" so the table never goes blank for no visible reason.
const activeFilter = computed(() =>
  attributionFilters.value.some((item) => item.key === attributionFilter.value) ? attributionFilter.value : "all",
);

const filteredRows = computed(() =>
  activeFilter.value === "all"
    ? taskRows.value
    : taskRows.value.filter((row) => row.attribution === activeFilter.value),
);

const gateResult = computed<GateResult | null>(() => {
  const gate = report.value?.gate ?? run.value?.gate;
  if (!gate || Object.keys(gate).length === 0) return null;
  return gate as unknown as GateResult;
});

const gateThresholds = computed(() => {
  const thresholds = gateResult.value?.thresholds;
  if (!thresholds) return [];
  return Object.entries(thresholds).map(([key, value]) => ({ key, value: String(value) }));
});

const dimensionRows = computed(() => {
  const fromSummary = report.value?.summary?.dimensions;
  if (fromSummary && Object.keys(fromSummary).length) {
    return Object.entries(fromSummary)
      .map(([name, score]) => ({ name, score: Number(score) }))
      .sort((a, b) => b.score - a.score);
  }
  const totals: Record<string, { sum: number; count: number }> = {};
  for (const result of Object.values(report.value?.tasks ?? {})) {
    const dims = result.score_report?.dimensions ?? {};
    for (const [name, score] of Object.entries(dims)) {
      const entry = (totals[name] ??= { sum: 0, count: 0 });
      entry.sum += Number(score) || 0;
      entry.count += 1;
    }
  }
  return Object.entries(totals)
    .map(([name, entry]) => ({ name, score: entry.count ? entry.sum / entry.count : 0 }))
    .sort((a, b) => b.score - a.score);
});

const riskVetoes = computed(() => {
  const fromSummary = report.value?.summary?.risk_vetoes;
  if (typeof fromSummary === "number") return fromSummary;
  return Object.values(report.value?.tasks ?? {}).filter(
    (result) => (result.score_report?.vetoes?.length ?? 0) > 0,
  ).length;
});

const summary = computed(() => {
  // The report (or the run row once finished) is authoritative; until then the
  // counters follow the live event stream so they keep ticking during a run.
  const finalSummary = report.value?.summary ?? run.value?.summary ?? {};
  const finalTotal = Number(finalSummary.total ?? 0);
  if (finalTotal > 0) {
    return {
      total: finalTotal,
      done: finalTotal,
      running: 0,
      passed: Number(finalSummary.passed ?? 0),
      failed: Number(finalSummary.failed ?? 0),
      skipped: Number(finalSummary.skipped ?? 0),
      flaky: Number(finalSummary.flaky_tasks ?? 0),
      avgScore:
        typeof finalSummary.avg_score === "number" ? finalSummary.avg_score.toFixed(2) : "—",
    };
  }
  const live = liveSummary.value;
  return {
    total: totalTasks.value ?? live.done,
    done: live.done,
    running: live.running,
    passed: live.passed,
    failed: live.failed,
    skipped: live.skipped,
    flaky: live.flaky,
    avgScore: live.avg === null ? "—" : live.avg.toFixed(2),
  };
});

const BUDGET_LABELS: Record<string, string> = {
  max_tasks: "任务数上限",
  max_duration_s: "运行时长上限",
  max_total_tokens: "Token 上限",
  max_cost_usd: "费用上限",
};

const budgetState = computed(() => {
  const state = report.value?.summary?.budget ?? run.value?.summary?.budget;
  return state?.exhausted ? state : null;
});

const budgetLabel = computed(() =>
  budgetState.value?.exhausted_by ? (BUDGET_LABELS[budgetState.value.exhausted_by] ?? budgetState.value.exhausted_by) : "预算",
);

const passRate = computed(() => {
  const { total, passed } = summary.value;
  return total > 0 ? Math.round((passed / total) * 100) : 0;
});

const ringStyle = computed(() => ({ "--ring-value": `${passRate.value * 3.6}deg` }));

const resultColumns = [
  { key: "id", label: "任务", width: 200 },
  { key: "status", label: "状态", width: 170 },
  { key: "score", label: "得分", width: 64, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "duration", label: "耗时", width: 84, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "attribution", label: "归因", width: 104 },
  { key: "reason", label: "未通过断言 / 跳过原因", width: 310 },
];

onMounted(async () => {
  // Components do not fall through native events reliably; bind scroll on the
  // VaDataTable root (the virtual-scroller shell) directly.
  resultsTableRef.value?.$el?.addEventListener("scroll", onResultsScroll, { passive: true });
  await refresh();
  try {
    events.value = await listEvents(props.id);
    const started = events.value.find((event) => event.type === "run_started");
    if (started && typeof started.payload.total === "number") totalTasks.value = started.payload.total;
    scrollEventsToBottom();
  } catch (error) {
    toast.error(errorMessage(error));
  }
  if (!terminal.value) startLive();
  loading.value = false;
});

onBeforeUnmount(() => {
  document.removeEventListener("visibilitychange", onVisibilityChange);
  resultsTableRef.value?.$el?.removeEventListener("scroll", onResultsScroll);
  stopLive();
});

const POLL_INTERVAL_MS = 1500;
const MAX_REFRESH_FAILURES = 3;

let refreshFailures = 0;

function stopPolling() {
  if (timer !== undefined) {
    window.clearInterval(timer);
    timer = undefined;
  }
}

function stopLive() {
  stopPolling();
  if (source) {
    source.close();
    source = undefined;
  }
}

function startPolling() {
  stopPolling();
  if (terminal.value || document.hidden) return;
  timer = window.setInterval(refresh, POLL_INTERVAL_MS);
}

// Keep SSE connected in the background but stop hammering the API with polls.
function onVisibilityChange() {
  if (document.hidden) {
    stopPolling();
  } else if (!terminal.value && source) {
    refresh();
    startPolling();
  }
}

function startLive() {
  stopLive();
  refreshFailures = 0;
  const after = events.value.length ? events.value[events.value.length - 1].seq : 0;
  source = streamEvents(
    props.id,
    after,
    (event) => mergeEvents([event]),
    () => {
      if (terminal.value) stopLive();
    },
  );
  document.removeEventListener("visibilitychange", onVisibilityChange);
  document.addEventListener("visibilitychange", onVisibilityChange);
  startPolling();
}

function mergeEvents(incoming: RunEvent[]) {
  let added = 0;
  let terminalSeen = false;
  for (const event of incoming) {
    if (events.value.some((item) => item.seq === event.seq)) continue;
    events.value.push(event);
    added += 1;
    if (["run_finished", "run_cancelled", "error"].includes(event.type)) terminalSeen = true;
    if (event.type === "run_started" && typeof event.payload.total === "number") {
      totalTasks.value = event.payload.total;
    }
  }
  if (!added) return;
  if (stickToBottom.value) scrollEventsToBottom();
  else unseenEvents.value += added;
  if (terminalSeen) void refresh();
}

function onEventsScroll() {
  const el = eventListRef.value;
  if (!el) return;
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= 24;
  stickToBottom.value = nearBottom;
  if (nearBottom) unseenEvents.value = 0;
}

function scrollEventsToBottom(behavior: ScrollBehavior = "auto") {
  void nextTick(() => {
    const el = eventListRef.value;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior });
    stickToBottom.value = true;
    unseenEvents.value = 0;
  });
}

function onResultsScroll() {
  const el = resultsTableRef.value?.$el;
  if (!el) return;
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= 24;
  stickToResults.value = nearBottom;
  if (nearBottom) unseenResults.value = 0;
}

function scrollResultsToBottom() {
  void nextTick(() => {
    // The VaDataTable root is the virtual-scroller shell with overflow:auto,
    // so it is the scroll container to move.
    const el = resultsTableRef.value?.$el;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight });
    stickToResults.value = true;
    unseenResults.value = 0;
  });
}

watch(
  () => taskRows.value.length,
  (now, before) => {
    if (now <= (before ?? 0)) return;
    if (stickToResults.value) scrollResultsToBottom();
    else unseenResults.value += now - (before ?? 0);
  },
);

async function refresh() {
  try {
    run.value = await getRun(props.id);
    refreshFailures = 0;
    if (run.value.report_path) await loadReport();
    // SSE is the live source; when it is down, sweep new events here so the
    // task rows and counters keep updating from the 1.5s poll instead.
    if (!source || source.readyState !== EventSource.OPEN) {
      const last = events.value.length ? events.value[events.value.length - 1].seq : 0;
      mergeEvents(await listEvents(props.id, last));
    }
    if (terminal.value) stopLive();
  } catch (error) {
    refreshFailures += 1;
    // A single blip (backend restart, tab waking up) should not kill live
    // updates; only give up after repeated failures, and toast just once.
    if (refreshFailures === 1) toast.error(errorMessage(error));
    if (refreshFailures >= MAX_REFRESH_FAILURES) {
      toast.warning("多次刷新失败，已暂停实时更新");
      stopLive();
    }
  }
}

async function loadReport() {
  try {
    report.value = await getReport(props.id);
    reportError.value = "";
    await loadAttribution();
  } catch (error) {
    reportError.value = errorMessage(error);
  }
}

let attributionAttempted = false;

// Reports written before attribution shipped have no inline verdicts; ask the
// API to recompute them once, and stay silent if that is not possible.
async function loadAttribution() {
  const inline = report.value?.attribution;
  if (inline && Object.keys(inline.tasks ?? {}).length) {
    attribution.value = inline;
    attributionAttempted = true;
    return;
  }
  if (attributionAttempted || !terminal.value) return;
  attributionAttempted = true;
  try {
    attribution.value = await getRunAttribution(props.id);
  } catch {
    attribution.value = null;
  }
}

function requestCancel() {
  confirmOpen.value = true;
}

async function confirmCancel() {
  confirmOpen.value = false;
  try {
    await cancelRun(props.id);
    toast.info("已请求取消");
    await refresh();
  } catch (error) {
    toast.error(errorMessage(error));
  }
}

async function rerun() {
  const current = run.value;
  if (!current) return;
  rerunLoading.value = true;
  try {
    const project = await getProject(current.project_id);
    const target = project.targets.find((item) => item.id === current.target_id);
    if (!target) {
      toast.error("原来的接入目标已被删除，请回项目页重新选择");
      return;
    }
    const next = await createRun({
      project_id: current.project_id,
      target: target.name,
      taskset: current.taskset_path,
      ...(current.taskset_version_id ? { taskset_version_id: current.taskset_version_id } : {}),
      ...(Number(current.trials ?? 1) > 1 ? { trials: Number(current.trials) } : {}),
    });
    router.push(`/runs/${next.id}`);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    rerunLoading.value = false;
  }
}

function failedChecks(result: TaskResult): string {
  const checks = result.score_report?.checks ?? [];
  return checks
    .filter((item) => !item.passed && !item.skipped)
    .map((item) => item.name)
    .join(", ");
}

function trialText(trials: Array<{ passed?: unknown }>): string {
  if (trials.length <= 1) return "";
  const passed = trials.filter((item) => item.passed === true).length;
  return passed === trials.length ? `${trials.length} 次全过` : `${passed}/${trials.length} 次通过`;
}

function eventText(event: RunEvent): string {
  const payload = event.payload;
  if (event.type === "task_started") return `开始任务 ${payload.task_id}`;
  if (event.type === "task_done") {
    const status = String(payload.status ?? "");
    return `任务 ${payload.task_id} · ${status === "passed" ? "通过" : status === "failed" ? "失败" : "跳过"}`;
  }
  if (event.type === "run_started") return `开始评测，目标 ${payload.target}`;
  if (event.type === "gate_ready") return `评测门禁：${payload.ok ? "通过" : "未通过"}`;
  if (event.type === "run_finished") return "评测完成";
  if (event.type === "suggestions_ready") return `生成 ${payload.count} 条建议`;
  if (event.type === "run_cancelled") return "评测已取消";
  if (event.type === "error") return `错误：${payload.message}`;
  return event.type;
}

function eventTone(event: RunEvent): Tone {
  if (event.type === "task_done") return event.payload.status === "failed" ? "danger" : "success";
  if (event.type === "error") return "danger";
  if (event.type === "gate_ready") return event.payload.ok ? "success" : "danger";
  if (event.type === "run_finished" || event.type === "suggestions_ready") return "success";
  return "info";
}
</script>

<template>
  <AppPageHeader title="评测运行" back @back="router.back()">
    <template #meta>
      <div class="run-meta">
        <span class="run-meta__id mono">{{ props.id }}</span>
        <div v-if="run" class="run-meta__chips">
          <StatusChip
            v-if="run.taskset_path"
            :label="`任务集 ${tasksetFileName}`"
            tone="info"
            :title="`任务集文件：${run.taskset_path}`"
          />
          <StatusChip
            v-if="run.taskset_version_id"
            :label="`任务集快照 v${run.taskset_version}`"
            tone="info"
            title="本次评测固定在开始时的任务集快照上，之后修改任务集文件不影响本次结果"
          />
          <StatusChip
            v-if="run.taskset_hash"
            :label="`内容指纹 ${run.taskset_hash.slice(0, 8)}`"
            tone="secondary"
            :title="`任务集内容 sha256：${run.taskset_hash}`"
          />
        </div>
      </div>
    </template>
    <template #actions>
      <StatusChip :label="statusMeta.label" :tone="statusMeta.tone" />
      <VaButton
        v-if="!terminal"
        color="danger"
        preset="secondary"
        class="ease-btn-outline ease-btn-danger"
        @click="requestCancel"
      >
        取消评测
      </VaButton>
      <VaButton v-if="report" preset="secondary" class="ease-btn-outline" @click="reportOpen = true">
        <AppIcon name="code" :size="16" />
        报告 JSON
      </VaButton>
      <VaButton
        v-if="run"
        preset="secondary"
        class="ease-btn-outline"
        @click="router.push(`/projects/${run.project_id}`)"
      >
        <AppIcon name="projects" :size="16" />
        返回项目
      </VaButton>
      <VaButton
        v-if="run?.status === 'finished'"
        class="ease-btn-primary"
        @click="router.push(`/runs/${props.id}/suggestions`)"
      >
        查看建议
      </VaButton>
    </template>
  </AppPageHeader>

  <VaAlert v-if="run?.error" title="评测未能完成" color="danger" border="left" class="block-gap">
    <p class="run-error">{{ run.error }}</p>
    <p class="muted hint">常见原因：接入目标未启动、凭据过期，或目标返回了错误响应。修复后可直接重新评测。</p>
    <div class="run-error__actions">
      <VaButton size="small" :loading="rerunLoading" @click="rerun">重新评测</VaButton>
      <VaButton
        size="small"
        preset="secondary"
        class="ease-btn-outline"
        @click="router.push(`/projects/${run.project_id}`)"
      >
        检查接入目标
      </VaButton>
    </div>
  </VaAlert>
  <VaAlert v-if="reportError" :title="reportError" color="warning" border="left" class="block-gap" />

  <section class="run-summary">
    <div class="ring" :style="ringStyle">
      <div class="ring__inner">
        <strong>{{ passRate }}%</strong>
        <span>通过率</span>
      </div>
    </div>
    <div class="run-summary__body">
      <div class="run-summary__head">
        <span class="eyebrow">评测概览</span>
        <h2 class="run-summary__title">
          {{ summary.passed }} / {{ summary.total }} 个任务通过
        </h2>
        <VaAlert v-if="budgetState" color="warning" border="left" class="budget-alert">
          <p>
            预算耗尽：{{ budgetLabel }}<template v-if="budgetState.skipped_tasks">
              · 跳过 {{ budgetState.skipped_tasks }} 个任务</template
            >。本次评测已正常结束，报告仅覆盖已执行的任务。
          </p>
        </VaAlert>
      </div>
      <div class="mini-stats">
        <div v-if="summary.running" class="mini-stat">
          <span>进行中</span>
          <strong class="tone-warning">{{ summary.running }}</strong>
        </div>
        <div class="mini-stat">
          <span>通过</span>
          <strong class="tone-success">{{ summary.passed }}</strong>
        </div>
        <div class="mini-stat">
          <span>失败</span>
          <strong class="tone-danger">{{ summary.failed }}</strong>
        </div>
        <div class="mini-stat">
          <span>跳过</span>
          <strong class="tone-muted">{{ summary.skipped }}</strong>
        </div>
        <div v-if="summary.flaky" class="mini-stat">
          <span>不稳定</span>
          <strong class="tone-warning">{{ summary.flaky }}</strong>
        </div>
        <div class="mini-stat">
          <span>平均分</span>
          <strong>{{ summary.avgScore }}</strong>
        </div>
      </div>
    </div>
  </section>

  <section v-if="gateResult" class="panel gate-panel block-gap">
    <div class="gate-head">
      <div class="gate-head__title">
        <h2 class="panel-title">评测门禁</h2>
        <StatusChip :label="gateResult.ok ? 'PASS' : 'FAIL'" :tone="gateResult.ok ? 'success' : 'danger'" />
      </div>
      <span v-if="typeof gateResult.pass_rate === 'number'" class="mono muted">
        通过率 {{ (gateResult.pass_rate * 100).toFixed(1) }}%
      </span>
    </div>
    <div v-if="gateThresholds.length" class="gate-thresholds">
      <span v-for="item in gateThresholds" :key="item.key" class="gate-threshold">
        <span class="muted">{{ item.key }}</span>
        <strong class="mono">{{ item.value }}</strong>
      </span>
    </div>
    <p v-if="gateResult.tags?.length" class="page-sub">
      子集标签：{{ gateResult.tags.join(", ") }}（{{ gateResult.tag_mode === "all" ? "全部匹配" : "任一匹配" }}）
    </p>
    <p v-if="gateResult.baseline" class="page-sub mono">基线：{{ gateResult.baseline }}</p>
    <ul v-if="gateResult.messages?.length" class="gate-list">
      <li v-for="(msg, idx) in gateResult.messages" :key="idx">{{ msg }}</li>
    </ul>
    <ul v-if="gateResult.regressions?.length" class="gate-list gate-list--danger">
      <li v-for="(item, idx) in gateResult.regressions" :key="idx">{{ item }}</li>
    </ul>
  </section>

  <section v-if="dimensionRows.length || riskVetoes" class="panel block-gap">
    <div class="gate-head">
      <h2 class="panel-title">Rubric 维度</h2>
      <StatusChip v-if="riskVetoes" :label="`风险否决 ${riskVetoes}`" tone="danger" />
    </div>
    <div class="dimension-list">
      <div v-for="item in dimensionRows" :key="item.name" class="dimension-row">
        <span class="dimension-row__name">{{ item.name }}</span>
        <span class="dimension-row__bar">
          <i :style="{ width: `${Math.max(0, Math.min(1, item.score)) * 100}%` }" />
        </span>
        <strong class="mono">{{ item.score.toFixed(2) }}</strong>
      </div>
    </div>
  </section>

  <div class="run-grid">
    <div class="panel panel--dark">
      <div class="event-head">
        <h2 class="panel-title">实时事件</h2>
        <button v-if="!stickToBottom" type="button" class="event-jump" @click="scrollEventsToBottom()">
          回到最新<template v-if="unseenEvents"> · {{ unseenEvents }} 条</template>
        </button>
      </div>
      <div
        v-if="events.length"
        ref="eventListRef"
        class="event-list"
        role="log"
        aria-live="polite"
        @scroll.passive="onEventsScroll"
      >
        <div v-for="event in events" :key="event.seq" class="event-row">
          <span class="seq">#{{ event.seq }}</span>
          <StatusChip :label="event.type" :tone="eventTone(event)" />
          <span class="event-text" :title="eventText(event)">{{ eventText(event) }}</span>
        </div>
      </div>
      <div v-else class="empty-box compact">等待事件…</div>
    </div>

    <div class="panel">
      <div class="event-head">
        <h2 class="panel-title">任务结果</h2>
        <button v-if="!stickToResults" type="button" class="results-jump" @click="scrollResultsToBottom()">
          回到最新<template v-if="unseenResults"> · {{ unseenResults }} 行</template>
        </button>
      </div>
      <div v-if="attributionFilters.length > 1" class="attribution-filter">
        <button
          v-for="item in attributionFilters"
          :key="item.key"
          type="button"
          class="attr-chip"
          :class="{ 'attr-chip--active': activeFilter === item.key }"
          @click="attributionFilter = item.key"
        >
          {{ item.label }}
          <span class="attr-chip__count">{{ item.count }}</span>
        </button>
      </div>
      <div class="table-wrap">
        <VaDataTable
          ref="resultsTableRef"
          class="ease-table results-table"
          :items="filteredRows"
          :columns="resultColumns"
          hoverable
          sticky-header
        >
          <template #cell(id)="{ rowData }">
            <span class="mono">{{ rowData.id }}</span>
          </template>
          <template #cell(status)="{ rowData }">
            <div class="status-chips">
              <StatusChip v-if="rowData.state === 'running'" label="进行中" tone="warning" />
              <StatusChip v-else-if="rowData.skipped" label="跳过" tone="info" />
              <StatusChip v-else-if="rowData.passed" label="通过" tone="success" />
              <StatusChip v-else label="失败" tone="danger" />
              <StatusChip v-if="rowData.vetoed" label="风险否决" tone="danger" />
              <StatusChip
                v-if="rowData.flaky"
                :label="`不稳定 · ${rowData.trialText}`"
                tone="warning"
              />
              <StatusChip
                v-else-if="rowData.trialText"
                :label="rowData.trialText"
                tone="info"
              />
            </div>
          </template>
          <template #cell(score)="{ rowData }">
            {{ rowData.state === "running" ? "—" : Number(rowData.score ?? 0).toFixed(2) }}
          </template>
          <template #cell(duration)="{ rowData }">
            <span class="mono muted">
              {{ rowData.state === "running" ? "—" : `${rowData.duration_ms} ms` }}
            </span>
          </template>
          <template #cell(attribution)="{ rowData }">
            <span v-if="rowData.attribution" class="mono muted">{{ categoryLabel(rowData.attribution) }}</span>
            <span v-else class="muted">—</span>
          </template>
          <template #cell(reason)="{ rowData }">
            <span class="mono muted reason-text">{{ rowData.reason || "—" }}</span>
          </template>
          <template #no-data>
            <div class="empty-box compact">
              {{ terminal ? "没有任务结果" : "评测进行中，任务结果会实时出现在这里" }}
            </div>
          </template>
        </VaDataTable>
      </div>
    </div>
  </div>

  <VaModal v-model="reportOpen" title="报告 JSON" size="large" close-button hide-default-actions>
    <pre class="diff-block report-json">{{ JSON.stringify(report, null, 2) }}</pre>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="reportOpen = false">关闭</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="confirmOpen" title="取消评测" max-width="480px" close-button hide-default-actions>
    <p class="confirm-text">确认取消这次评测？已产生的轨迹会保留。</p>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="confirmOpen = false">继续等待</VaButton>
        <VaButton color="danger" @click="confirmCancel">确认取消</VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.run-meta {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  margin-top: 8px;
}

.run-meta__id {
  font-size: 12px;
  color: var(--ease-muted);
  word-break: break-all;
}

.run-meta__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.run-error {
  margin: 0 0 6px;
  word-break: break-word;
}

.run-error__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}

.run-summary {
  display: flex;
  align-items: center;
  gap: 32px;
  padding: 24px;
  margin-bottom: 16px;
  border-radius: var(--ease-radius-xl);
  background: var(--ease-surface);
  box-shadow: var(--ease-shadow-card);
}

.ring {
  flex: none;
  position: relative;
  width: 124px;
  height: 124px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: conic-gradient(
    var(--ease-ink) 0 var(--ring-value),
    var(--ease-line) var(--ring-value) 360deg
  );
}

.ring::after {
  content: "";
  position: absolute;
  top: -2px;
  left: calc(50% - 4px);
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ease-accent);
  box-shadow: 0 0 0 3px var(--ease-surface);
}

.ring__inner {
  width: 92px;
  height: 92px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  border-radius: 50%;
  background: var(--ease-surface);
}

.ring__inner strong {
  font-size: 28px;
  font-weight: 600;
  line-height: 1.1;
  letter-spacing: 0;
  font-variant-numeric: tabular-nums;
}

.ring__inner span {
  font-size: 12px;
  font-weight: 500;
  letter-spacing: 0;
  color: var(--ease-muted);
}

.run-summary__body {
  flex: 1;
  min-width: 0;
}

.budget-alert {
  margin-top: 12px;
}

.budget-alert p {
  margin: 0;
}

.run-summary__title {
  margin: 8px 0 4px;
  font-size: 20px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: 0;
}

.mini-stats {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px;
  margin-top: 16px;
}

.mini-stat {
  min-width: 0;
  padding: 12px 16px;
  border-radius: var(--ease-radius-md);
  background: var(--ease-surface-alt);
}

.mini-stat span {
  display: block;
  font-size: 12px;
  font-weight: 500;
  letter-spacing: 0;
  color: var(--ease-muted);
}

.mini-stat strong {
  display: block;
  margin-top: 4px;
  font-size: 20px;
  font-weight: 600;
  line-height: 1.25;
  letter-spacing: 0;
  font-variant-numeric: tabular-nums;
}

.tone-success {
  color: var(--ease-success-ink);
}

.tone-danger {
  color: var(--ease-danger-ink);
}

.tone-warning {
  color: var(--ease-warning-ink);
}

.tone-muted {
  color: var(--ease-muted);
}

.run-grid {
  display: grid;
  grid-template-columns: minmax(340px, 1.1fr) minmax(460px, 2fr);
  gap: 16px;
  align-items: start;
}

.run-grid > * {
  min-width: 0;
}

.event-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
}

.event-head .panel-title {
  margin-bottom: 0;
}

.event-jump {
  flex: none;
  padding: 6px 12px;
  border: 1px solid var(--ease-dark-line);
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.08);
  color: var(--ease-dark-ink);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  cursor: pointer;
  transition: background-color 0.12s ease;
}

.event-jump:hover {
  background: rgba(255, 255, 255, 0.16);
}

.event-jump:focus-visible {
  outline: 2px solid var(--ease-accent);
  outline-offset: 2px;
}

.event-text {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.reason-text {
  white-space: normal;
  overflow-wrap: break-word;
}

.gate-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.gate-head .panel-title {
  margin-bottom: 0;
}

.gate-head__title {
  display: flex;
  align-items: center;
  gap: 10px;
}

.gate-thresholds {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
}

.gate-threshold {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--ease-surface-alt);
  font-size: 12px;
}

.gate-list {
  margin: 8px 0 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.7;
}

.gate-list--danger {
  color: var(--ease-danger-ink);
}

.dimension-list {
  display: grid;
  gap: 8px;
}

.dimension-row {
  display: grid;
  grid-template-columns: 120px minmax(0, 1fr) 56px;
  align-items: center;
  gap: 12px;
  font-size: 13px;
}

.dimension-row__name {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.dimension-row__bar {
  height: 8px;
  border-radius: 999px;
  background: var(--ease-line);
  overflow: hidden;
}

.dimension-row__bar i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--ease-ink);
}

.dimension-row strong {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.attribution-filter {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 12px;
}

.attr-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--ease-line);
  border-radius: 999px;
  background: var(--ease-surface);
  color: var(--ease-ink);
  font: inherit;
  font-size: 12px;
  line-height: 1.5;
  cursor: pointer;
  transition: background-color 0.12s ease, border-color 0.12s ease;
}

.attr-chip:hover {
  border-color: var(--ease-ink);
}

.attr-chip:focus-visible {
  outline: 2px solid var(--ease-accent);
  outline-offset: 2px;
}

.attr-chip--active {
  border-color: var(--ease-ink);
  background: var(--ease-ink);
  color: var(--ease-surface);
}

.attr-chip__count {
  font-variant-numeric: tabular-nums;
  opacity: 0.7;
}

.status-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  align-items: center;
}

.results-table {
  max-height: 480px;
}

/* Light-surface variant of .event-jump for the results panel. */
.results-jump {
  flex: none;
  padding: 6px 12px;
  border: 1px solid var(--ease-line);
  border-radius: 999px;
  background: var(--ease-surface);
  color: var(--ease-ink);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  cursor: pointer;
  transition: background-color 0.12s ease, border-color 0.12s ease;
}

.results-jump:hover {
  border-color: var(--ease-ink);
}

.results-jump:focus-visible {
  outline: 2px solid var(--ease-accent);
  outline-offset: 2px;
}

@media (max-width: 559px) {
  .dimension-row {
    grid-template-columns: 88px minmax(0, 1fr) 48px;
  }
}

.empty-box.compact {
  padding: 24px;
  font-size: 14px;
}

.report-json {
  max-height: 62vh;
  overflow: auto;
}

.confirm-text {
  margin: 0;
  line-height: 1.7;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

@media (max-width: 900px) {
  .run-summary {
    flex-direction: column;
    align-items: center;
    gap: 16px;
  }

  .run-summary__body {
    width: 100%;
  }

  .run-summary__head {
    text-align: left;
  }

  .mini-stats {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

/* The result table needs room for its fixed columns; below this width keep a
   single column so the text does not get squeezed into vertical stacks. */
@media (max-width: 1199px) {
  .run-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 559px) {
  .run-summary {
    padding: 20px 16px;
  }

  .ring {
    width: 108px;
    height: 108px;
  }

  .ring__inner {
    width: 80px;
    height: 80px;
  }

  .ring__inner strong {
    font-size: 22px;
  }

  .run-summary__title {
    font-size: 18px;
  }

  .mini-stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .mini-stats > .mini-stat:last-child:nth-child(odd) {
    grid-column: span 2;
  }
}
</style>
