<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import { cancelRun, errorMessage, getReport, getRun, listEvents, streamEvents } from "../api";
import type { Report, Run, RunEvent, TaskResult } from "../types";

const props = defineProps<{ id: string }>();
const router = useRouter();
const toast = useAppToast();

const run = ref<Run | null>(null);
const events = ref<RunEvent[]>([]);
const report = ref<Report | null>(null);
const reportError = ref("");
const loading = ref(true);
const reportOpen = ref(false);
const confirmOpen = ref(false);

type Tone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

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

const taskRows = computed(() =>
  Object.entries(report.value?.tasks ?? {}).map(([id, result]) => ({ id, ...result })),
);

const summary = computed(() => ({
  total: run.value?.summary.total ?? 0,
  passed: run.value?.summary.passed ?? 0,
  failed: run.value?.summary.failed ?? 0,
  skipped: run.value?.summary.skipped ?? 0,
  avgScore:
    typeof run.value?.summary.avg_score === "number" ? run.value.summary.avg_score.toFixed(2) : "—",
}));

const passRate = computed(() => {
  const { total, passed } = summary.value;
  return total > 0 ? Math.round((passed / total) * 100) : 0;
});

const ringStyle = computed(() => ({ "--ring-value": `${passRate.value * 3.6}deg` }));

const resultColumns = [
  { key: "id", label: "任务", width: 120 },
  { key: "status", label: "状态", width: 76 },
  { key: "score", label: "得分", width: 64, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "duration", label: "耗时", width: 84, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "reason", label: "未通过断言 / 跳过原因" },
];

onMounted(async () => {
  await refresh();
  try {
    events.value = await listEvents(props.id);
  } catch (error) {
    toast.error(errorMessage(error));
  }
  if (!terminal.value) startLive();
  loading.value = false;
});

onBeforeUnmount(stopLive);

function stopLive() {
  if (timer !== undefined) {
    window.clearInterval(timer);
    timer = undefined;
  }
  if (source) {
    source.close();
    source = undefined;
  }
}

function startLive() {
  stopLive();
  const after = events.value.length ? events.value[events.value.length - 1].seq : 0;
  source = streamEvents(
    props.id,
    after,
    (event) => {
      if (events.value.some((item) => item.seq === event.seq)) return;
      events.value.push(event);
      if (["run_finished", "run_cancelled", "error"].includes(event.type)) {
        refresh();
      }
    },
    () => {
      if (terminal.value) stopLive();
    },
  );
  timer = window.setInterval(refresh, 1500);
}

async function refresh() {
  try {
    run.value = await getRun(props.id);
    if (run.value.report_path) await loadReport();
    if (terminal.value) stopLive();
  } catch (error) {
    toast.error(errorMessage(error));
    stopLive();
  }
}

async function loadReport() {
  try {
    report.value = await getReport(props.id);
    reportError.value = "";
  } catch (error) {
    reportError.value = errorMessage(error);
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

function failedChecks(result: TaskResult): string {
  const checks = result.score_report?.checks ?? [];
  return checks
    .filter((item) => !item.passed && !item.skipped)
    .map((item) => item.name)
    .join(", ");
}

function eventText(event: RunEvent): string {
  const payload = event.payload;
  if (event.type === "task_started") return `开始任务 ${payload.task_id}`;
  if (event.type === "task_done") {
    const status = String(payload.status ?? "");
    return `任务 ${payload.task_id} · ${status === "passed" ? "通过" : status === "failed" ? "失败" : "跳过"}`;
  }
  if (event.type === "run_started") return `开始评测，目标 ${payload.target}`;
  if (event.type === "run_finished") return "评测完成";
  if (event.type === "suggestions_ready") return `生成 ${payload.count} 条建议`;
  if (event.type === "run_cancelled") return "评测已取消";
  if (event.type === "error") return `错误：${payload.message}`;
  return event.type;
}

function eventTone(event: RunEvent): Tone {
  if (event.type === "task_done") return event.payload.status === "failed" ? "danger" : "success";
  if (event.type === "error") return "danger";
  if (event.type === "run_finished" || event.type === "suggestions_ready") return "success";
  return "info";
}
</script>

<template>
  <AppPageHeader title="评测运行" back @back="router.back()">
    <template #meta>
      <p class="page-sub mono run-meta">
        {{ props.id }}
        <span v-if="run?.taskset_path"> · {{ run.taskset_path }}</span>
      </p>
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
        v-if="run?.status === 'finished'"
        class="ease-btn-primary"
        @click="router.push(`/runs/${props.id}/suggestions`)"
      >
        查看建议
      </VaButton>
    </template>
  </AppPageHeader>

  <VaAlert v-if="run?.error" :title="run.error" color="danger" border="left" class="block-gap" />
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
        <p class="page-sub">
          平均分 {{ summary.avgScore }} · 失败 {{ summary.failed }} 个 · 能力缺失跳过
          {{ summary.skipped }} 个。
        </p>
      </div>
      <div class="mini-stats">
        <div class="mini-stat">
          <span>任务总数</span>
          <strong>{{ summary.total }}</strong>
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
        <div class="mini-stat">
          <span>平均分</span>
          <strong>{{ summary.avgScore }}</strong>
        </div>
      </div>
    </div>
  </section>

  <div class="run-grid">
    <div class="panel panel--dark">
      <h2 class="panel-title">实时事件</h2>
      <div v-if="events.length" class="event-list">
        <div v-for="event in events" :key="event.seq" class="event-row">
          <span class="seq">#{{ event.seq }}</span>
          <StatusChip :label="event.type" :tone="eventTone(event)" />
          <span class="event-text" :title="eventText(event)">{{ eventText(event) }}</span>
        </div>
      </div>
      <div v-else class="empty-box compact">等待事件…</div>
    </div>

    <div class="panel">
      <h2 class="panel-title">任务结果</h2>
      <div class="table-wrap">
        <VaDataTable class="ease-table" :items="taskRows" :columns="resultColumns" hoverable>
          <template #cell(id)="{ rowData }">
            <span class="mono">{{ rowData.id }}</span>
          </template>
          <template #cell(status)="{ rowData }">
            <StatusChip v-if="rowData.skipped" label="跳过" tone="info" />
            <StatusChip v-else-if="rowData.passed" label="通过" tone="success" />
            <StatusChip v-else label="失败" tone="danger" />
          </template>
          <template #cell(score)="{ rowData }">
            {{ Number(rowData.score ?? 0).toFixed(2) }}
          </template>
          <template #cell(duration)="{ rowData }">
            <span class="mono muted">{{ rowData.duration_ms }} ms</span>
          </template>
          <template #cell(reason)="{ rowData }">
            <span class="mono muted reason-text">
              {{ rowData.skipped ? rowData.skip_reason : failedChecks(rowData) || "—" }}
            </span>
          </template>
          <template #no-data>
            <div class="empty-box compact">
              {{ terminal ? "没有任务结果" : "评测进行中，结果会在完成后出现在这里" }}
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
  margin-top: 8px;
  word-break: break-all;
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

.event-text {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.reason-text {
  white-space: normal;
  overflow-wrap: anywhere;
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
