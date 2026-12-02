<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { useRouter } from "vue-router";

import AppCollapse from "../components/AppCollapse.vue";
import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import LoadErrorState from "../components/LoadErrorState.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  createRun,
  createTarget,
  deleteTarget,
  errorMessage,
  getProject,
  getSurfaceContent,
  listSurfaces,
  listTasksets,
  scanProjectSurfaces,
  targetDown,
  targetHealth,
  targetUp,
  updateTarget,
} from "../api";
import { useEaseStore } from "../stores/ease";
import type {
  Anchor,
  Project,
  RunBudget,
  SurfaceFile,
  SurfaceListing,
  Target,
  TargetHealth,
  TasksetEntry,
} from "../types";

const props = defineProps<{ id: string }>();
const store = useEaseStore();
const router = useRouter();
const toast = useAppToast();

const project = ref<Project | null>(null);
const surfaces = ref<SurfaceListing | null>(null);
const loading = ref(false);
const projectError = ref("");
const surfaceError = ref("");
const tasksetError = ref("");
const tasksets = ref<TasksetEntry[]>([]);
const tasksetDirectory = ref("");
const starting = ref(false);
const previewOpen = ref(false);
const preview = reactive({ path: "", text: "", loading: false });
const anchorScan = reactive({ running: false, error: "", truncated: false, count: -1 });
const anchorsByPath = ref<Record<string, Anchor[]>>({});

type ChipTone = "primary" | "success" | "warning" | "danger" | "info" | "secondary";

const targetTypes = [
  { value: "http_json", label: "http_json · 自定义 HTTP/SSE" },
  { value: "http_openai", label: "http_openai · OpenAI 兼容" },
  { value: "process_http", label: "process_http · EASE 托管进程" },
  { value: "evolva_native", label: "evolva_native · 内置 agent" },
];

const configTemplates: Record<string, Record<string, unknown>> = {
  http_json: {
    base_url: "http://127.0.0.1:3000",
    health_path: "/health",
    path: "/api/chat",
    method: "POST",
    request: {},
  },
  http_openai: { base_url: "http://127.0.0.1:3000/v1", model: "", api_key_env: "" },
  process_http: {
    command: ["pnpm", "run", "dev"],
    cwd: ".",
    health_path: "/health",
    port: 3000,
    startup_timeout_s: 60,
  },
  evolva_native: {},
};

const targetModalOpen = ref(false);
const targetSaving = ref(false);
const targetEditing = ref<Target | null>(null);
const targetForm = reactive({ name: "", type: "http_json", configText: "" });
const targetActionId = ref("");
const healthById = reactive<Record<string, TargetHealth>>({});
const deleteTargetOpen = ref(false);
const deleteTargetRow = ref<Target | null>(null);
const deleteTargetLoading = ref(false);

watch(
  () => targetForm.type,
  (type) => {
    if (!targetEditing.value) {
      targetForm.configText = JSON.stringify(configTemplates[type] ?? {}, null, 2);
    }
  },
);

function openTargetCreate() {
  targetEditing.value = null;
  targetForm.name = "";
  targetForm.type = "http_json";
  targetForm.configText = JSON.stringify(configTemplates.http_json, null, 2);
  targetModalOpen.value = true;
}

function openTargetEdit(target: Target) {
  targetEditing.value = target;
  targetForm.name = target.name;
  targetForm.type = target.type;
  targetForm.configText = JSON.stringify(target.config ?? {}, null, 2);
  targetModalOpen.value = true;
}

async function saveTarget() {
  if (!project.value) return;
  const name = targetForm.name.trim();
  if (!name) {
    toast.warning("请填写目标名称");
    return;
  }
  let config: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(targetForm.configText || "{}");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("not an object");
    config = parsed as Record<string, unknown>;
  } catch {
    toast.error("连接配置必须是合法的 JSON 对象");
    return;
  }
  targetSaving.value = true;
  try {
    if (targetEditing.value) {
      await updateTarget(targetEditing.value.id, { name, type: targetForm.type, config });
      toast.success("目标已更新");
    } else {
      await createTarget(project.value.id, { name, type: targetForm.type, config });
      toast.success("目标已创建");
    }
    targetModalOpen.value = false;
    await load();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    targetSaving.value = false;
  }
}

async function toggleTarget(target: Target) {
  targetActionId.value = target.id;
  try {
    if (target.status === "running") {
      await targetDown(target.id);
      toast.success(`已停止 ${target.name}`);
    } else {
      await targetUp(target.id);
      toast.success(`已启动 ${target.name}`);
    }
    await load();
    await checkTargetHealth(target);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    targetActionId.value = "";
  }
}

async function checkTargetHealth(target: Target, silent = false) {
  targetActionId.value = target.id;
  try {
    const health = await targetHealth(target.id);
    healthById[target.id] = health;
    if (silent) return;
    if (health.healthy) toast.success(`${target.name} 可达`);
    else toast.warning(`${target.name} 不可达：${health.detail}`);
  } catch (error) {
    if (!silent) toast.error(errorMessage(error));
  } finally {
    targetActionId.value = "";
  }
}

function askDeleteTarget(target: Target) {
  deleteTargetRow.value = target;
  deleteTargetOpen.value = true;
}

async function confirmDeleteTarget() {
  const target = deleteTargetRow.value;
  if (!target) return;
  deleteTargetLoading.value = true;
  try {
    await deleteTarget(target.id);
    deleteTargetOpen.value = false;
    deleteTargetRow.value = null;
    await load();
    toast.success("目标已删除");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    deleteTargetLoading.value = false;
  }
}

function targetStatusLabel(target: Target): string {
  const health = healthById[target.id];
  if (target.lifecycle === "managed") {
    if (target.status === "running") return "运行中";
    if (target.status === "error") return "启动失败";
    return "已停止";
  }
  if (health) return health.healthy ? "可达" : "不可达";
  return "未探测";
}

function targetStatusTone(target: Target): ChipTone {
  const health = healthById[target.id];
  if (target.lifecycle === "managed") {
    if (target.status === "running") return "success";
    if (target.status === "error") return "danger";
    return "info";
  }
  if (health) return health.healthy ? "success" : "danger";
  return "info";
}

const form = reactive({
  target: "",
  taskset: "",
  max_tasks: "",
  max_duration_s: "",
  max_total_tokens: "",
  max_cost_usd: "",
  trials: "1",
});

const selectedTarget = computed(
  () => project.value?.targets.find((item) => item.name === form.target) ?? null,
);

const selectedHealth = computed(() => {
  const target = selectedTarget.value;
  return target ? healthById[target.id] : undefined;
});

// Probe as soon as an external target is selected so the first click does not
// fail with a cryptic connection error.
watch(
  () => form.target,
  (name) => {
    const target = project.value?.targets.find((item) => item.name === name);
    if (!target || target.lifecycle === "managed" || healthById[target.id]) return;
    void checkTargetHealth(target, true);
  },
);

const tasksetOptions = computed(() =>
  tasksets.value.map((item) => ({ ...item, label: `${item.name} · ${item.count} 条` })),
);

const targetColumns = [
  { key: "name", label: "名称", width: 140 },
  { key: "type", label: "类型", width: 150 },
  { key: "lifecycle", label: "接入方式", width: 150 },
  { key: "status", label: "状态", width: 110 },
  { key: "config", label: "连接配置" },
  { key: "actions", label: "操作", width: 250, thAlign: "right" as const, tdAlign: "right" as const },
];

const surfaceColumns = [
  { key: "key", label: "分组", width: 130 },
  { key: "path", label: "文件" },
  { key: "lines", label: "行数", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "anchors", label: "锚点", width: 80, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "actions", label: "操作", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
];

function pickTaskset(list: TasksetEntry[]): string {
  if (!list.length) return "";
  const remembered = store.tasksetFor(props.id);
  if (remembered && list.some((item) => item.path === remembered)) return remembered;
  const legacy = store.taskset;
  if (legacy && list.some((item) => item.path === legacy)) return legacy;
  if (legacy && tasksetDirectory.value && legacy.startsWith(tasksetDirectory.value)) {
    return legacy;
  }
  return list[0]?.path ?? "";
}

async function load() {
  loading.value = true;
  projectError.value = "";
  surfaceError.value = "";
  tasksetError.value = "";
  tasksets.value = [];
  tasksetDirectory.value = "";
  form.taskset = "";
  for (const key of Object.keys(healthById)) delete healthById[key];
  try {
    project.value = await getProject(props.id);
    store.rememberProject(props.id);
    const targetNames = project.value.targets.map((item) => item.name);
    if (!form.target || !targetNames.includes(form.target)) {
      form.target = targetNames[0] ?? "";
    }
    const [surfaceResult, tasksetResult] = await Promise.all([
      listSurfaces(props.id).then(
        (value) => ({ ok: true as const, value }),
        (reason) => ({ ok: false as const, reason }),
      ),
      listTasksets(props.id).then(
        (value) => ({ ok: true as const, value }),
        (reason) => ({ ok: false as const, reason }),
      ),
    ]);
    if (surfaceResult.ok) {
      surfaces.value = surfaceResult.value;
    } else {
      surfaces.value = null;
      surfaceError.value = errorMessage(surfaceResult.reason);
    }
    if (tasksetResult.ok) {
      tasksets.value = tasksetResult.value.tasksets;
      tasksetDirectory.value = tasksetResult.value.directory;
      form.taskset = pickTaskset(tasksetResult.value.tasksets);
    } else {
      tasksetError.value = errorMessage(tasksetResult.reason);
    }
  } catch (error) {
    const message = errorMessage(error);
    projectError.value = message;
    toast.error(message);
    project.value = null;
  } finally {
    loading.value = false;
  }
}

onMounted(load);
watch(() => props.id, load);

async function openSurface(file: SurfaceFile) {
  previewOpen.value = true;
  preview.path = file.path;
  preview.text = "";
  preview.loading = true;
  try {
    const data = await getSurfaceContent(props.id, file.path);
    preview.text = data.text;
  } catch (error) {
    preview.text = errorMessage(error);
  } finally {
    preview.loading = false;
  }
}

// undefined = no budget, null = invalid (already reported to the user).
function buildBudget(): RunBudget | undefined | null {
  const budget: RunBudget = {};
  const fields: [keyof RunBudget, string][] = [
    ["max_tasks", form.max_tasks],
    ["max_duration_s", form.max_duration_s],
    ["max_total_tokens", form.max_total_tokens],
    ["max_cost_usd", form.max_cost_usd],
  ];
  for (const [key, raw] of fields) {
    if (raw.trim() === "") continue;
    const value = Number(raw);
    if (Number.isNaN(value) || value < 0) {
      toast.error("预算必须是大于等于 0 的数字，留空表示不限制");
      return null;
    }
    budget[key] = value;
  }
  return Object.keys(budget).length ? budget : undefined;
}

function anchorCount(path: string): string {
  if (anchorScan.count < 0) return "—";
  return String(anchorsByPath.value[path]?.length ?? 0);
}

function anchorLabel(anchor: Anchor): string {
  return `L${anchor.line_start}-${anchor.line_end} · ${anchor.title} · ${anchor.selector}`;
}

async function scanAnchors() {
  if (!project.value) return;
  anchorScan.running = true;
  anchorScan.error = "";
  try {
    const result = await scanProjectSurfaces(props.id, {});
    const map: Record<string, Anchor[]> = {};
    for (const file of result.files) map[file.path] = file.anchors;
    anchorsByPath.value = map;
    anchorScan.count = result.anchor_count;
    anchorScan.truncated = Boolean(result.truncated);
    toast.success(`扫描完成：${result.anchor_count} 个锚点`);
  } catch (error) {
    anchorScan.error = errorMessage(error);
    toast.error(anchorScan.error);
  } finally {
    anchorScan.running = false;
  }
}

async function startRun() {
  if (!project.value) return;
  if (!form.target) {
    toast.warning("请选择一个接入目标");
    return;
  }
  if (!form.taskset) {
    toast.warning("请选择任务集");
    return;
  }
  const budget = buildBudget();
  if (budget === null) return;
  const trials = Number(form.trials || "1");
  if (!Number.isInteger(trials) || trials < 1 || trials > 3) {
    toast.warning("重复执行次数必须为 1–3");
    return;
  }
  starting.value = true;
  try {
    const run = await createRun({
      project_id: project.value.id,
      target: form.target,
      taskset: form.taskset,
      ...(budget ? { budget } : {}),
      ...(trials > 1 ? { trials } : {}),
    });
    store.rememberProjectTaskset(project.value.id, form.taskset);
    router.push(`/runs/${run.id}`);
  } catch (error) {
    // Backend preflight rejects unreachable targets or expired credentials;
    // refresh the status chip so the page reflects why the run did not start.
    const target = selectedTarget.value;
    if (target) void checkTargetHealth(target, true);
    toast.error(errorMessage(error));
  } finally {
    starting.value = false;
  }
}
</script>

<template>
  <AppPageHeader
    :title="project?.name ?? props.id"
    back
    back-label="返回项目列表"
    @back="router.push('/projects')"
  >
    <template #meta>
      <p v-if="project" class="page-sub mono">{{ project.root }}</p>
    </template>
    <template #actions>
      <VaButton preset="secondary" class="ease-btn-outline" @click="router.push(`/projects/${props.id}/changes`)">
        <AppIcon name="history" :size="16" />
        变更记录
      </VaButton>
      <VaButton
        preset="secondary"
        class="ease-btn-outline"
        @click="router.push({ path: '/experience', query: { project_id: props.id } })"
      >
        <AppIcon name="experience" :size="16" />
        经验库
      </VaButton>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="loading" @click="load">
        <AppIcon name="refresh" :size="16" />
        刷新
      </VaButton>
    </template>
  </AppPageHeader>

  <VaInnerLoading :loading="loading">
    <template v-if="project">
      <div class="panel">
        <h2 class="panel-title">项目档案</h2>
        <dl class="detail-grid">
          <div>
            <dt>项目 ID</dt>
            <dd class="mono">{{ project.id }}</dd>
          </div>
          <div>
            <dt>Manifest</dt>
            <dd class="mono">{{ project.manifest_path }}</dd>
          </div>
          <div>
            <dt>接入目标</dt>
            <dd>{{ project.targets.length }} 个</dd>
          </div>
          <div>
            <dt>Surface 声明</dt>
            <dd>{{ Object.keys(project.manifest.surfaces ?? {}).length }} 组</dd>
          </div>
        </dl>
      </div>

      <div class="panel">
        <div class="panel-heading">
          <h2 class="panel-title">接入目标</h2>
          <VaButton size="small" class="ease-btn-primary" @click="openTargetCreate">
            <AppIcon name="plus" :size="16" />
            新增目标
          </VaButton>
        </div>
        <div class="table-wrap">
          <VaDataTable class="ease-table" :items="project.targets" :columns="targetColumns" hoverable>
            <template #cell(name)="{ rowData }">
              <span class="cell-strong">{{ rowData.name }}</span>
            </template>
            <template #cell(type)="{ rowData }">
              <span class="mono">{{ rowData.type }}</span>
            </template>
            <template #cell(lifecycle)="{ rowData }">
              <StatusChip
                :label="rowData.lifecycle === 'managed' ? '托管启动' : '外部服务（自行启动）'"
                :tone="rowData.lifecycle === 'managed' ? 'success' : 'info'"
              />
            </template>
            <template #cell(status)="{ rowData }">
              <span :title="healthById[rowData.id]?.detail || ''">
                <StatusChip :label="targetStatusLabel(rowData)" :tone="targetStatusTone(rowData)" />
              </span>
            </template>
            <template #cell(config)="{ rowData }">
              <span class="mono muted">
                {{ rowData.config.base_url || rowData.config.command || "—" }}
              </span>
            </template>
            <template #cell(actions)="{ rowData }">
              <div class="row-actions">
                <VaButton
                  preset="secondary"
                  size="small"
                  class="ease-btn-outline"
                  :loading="targetActionId === rowData.id"
                  @click="checkTargetHealth(rowData)"
                >
                  探测
                </VaButton>
                <VaButton
                  v-if="rowData.lifecycle === 'managed'"
                  preset="secondary"
                  size="small"
                  class="ease-btn-outline"
                  :loading="targetActionId === rowData.id"
                  @click="toggleTarget(rowData)"
                >
                  {{ rowData.status === "running" ? "停止" : "启动" }}
                </VaButton>
                <VaButton
                  preset="secondary"
                  size="small"
                  class="ease-btn-outline"
                  @click="openTargetEdit(rowData)"
                >
                  编辑
                </VaButton>
                <VaButton
                  preset="secondary"
                  size="small"
                  class="ease-btn-outline"
                  @click="askDeleteTarget(rowData)"
                >
                  删除
                </VaButton>
              </div>
            </template>
          </VaDataTable>
        </div>
        <p class="page-sub hint">
          在线新增/编辑的目标保存在 EASE 数据库，不会改写被检项目的 manifest；托管目标可在此启动/停止，外部目标只做健康探测。
        </p>
      </div>

      <div class="panel">
        <div class="panel-heading">
          <h2 class="panel-title">可读 Surface（写回仅限此处声明）</h2>
          <VaButton
            size="small"
            preset="secondary"
            class="ease-btn-outline"
            :loading="anchorScan.running"
            :disabled="!surfaces || !surfaces.files.length"
            @click="scanAnchors"
          >
            <AppIcon name="search" :size="16" />
            扫描锚点
          </VaButton>
        </div>
        <VaAlert v-if="surfaceError" :title="surfaceError" color="warning" border="left" class="block-gap" />
        <VaAlert v-if="anchorScan.error" :title="anchorScan.error" color="warning" border="left" class="block-gap" />
        <VaAlert
          v-if="anchorScan.truncated"
          title="锚点数量超过单文件上限，结果已截断"
          color="warning"
          border="left"
          class="block-gap"
        />
        <div v-if="surfaces && surfaces.files.length" class="table-wrap">
          <VaDataTable class="ease-table" :items="surfaces.files" :columns="surfaceColumns" hoverable>
            <template #cell(key)="{ rowData }">
              <span class="cell-strong">{{ rowData.key }}</span>
            </template>
            <template #cell(path)="{ rowData }">
              <span class="mono">{{ rowData.path }}</span>
            </template>
            <template #cell(lines)="{ rowData }">{{ rowData.lines }}</template>
            <template #cell(anchors)="{ rowData }">{{ anchorCount(rowData.path) }}</template>
            <template #cell(actions)="{ rowData }">
              <button
                type="button"
                class="ease-icon-btn"
                title="预览文件"
                aria-label="预览文件"
                @click="openSurface(rowData)"
              >
                <AppIcon name="eye" :size="16" />
              </button>
            </template>
          </VaDataTable>
        </div>
        <AppEmptyState
          v-else
          icon="code"
          title="未声明可读 surface"
          description="在 project.yaml 里声明 surfaces 后，EASE 才能把失败证据锚定到具体提示词/技能文件并生成 diff。例如："
        >
          <template #description>
            <pre class="diff-block yaml-example">surfaces:
  prompt:
    - prompts/*.md
  skills:
    - skills/**/*.md
safety:
  deny_paths: [.git, node_modules]</pre>
          </template>
        </AppEmptyState>
      </div>

      <div class="panel">
        <h2 class="panel-title">开始一次评测</h2>
        <div class="run-form">
          <label class="field">
            <span class="field__label">接入目标</span>
            <VaSelect
              v-model="form.target"
              :options="project.targets"
              text-by="name"
              value-by="name"
              placeholder="选择 target"
            />
          </label>
          <label class="field field--wide">
            <span class="field__label">任务集</span>
            <VaSelect
              v-model="form.taskset"
              :options="tasksetOptions"
              text-by="label"
              value-by="path"
              placeholder="选择任务集"
              :disabled="!tasksets.length"
            />
          </label>
        </div>
        <AppCollapse title="高级设置（可选）" class="block-gap">
          <div class="budget-form">
            <label class="field">
              <span class="field__label">每任务重复次数（1–3）</span>
              <VaInput v-model="form.trials" type="number" min="1" max="3" placeholder="1" />
            </label>
            <label class="field">
              <span class="field__label">最多任务数</span>
              <VaInput v-model="form.max_tasks" type="number" min="0" placeholder="不限" />
            </label>
            <label class="field">
              <span class="field__label">最长运行时间（秒）</span>
              <VaInput v-model="form.max_duration_s" type="number" min="0" placeholder="不限" />
            </label>
            <label class="field">
              <span class="field__label">Token 上限</span>
              <VaInput v-model="form.max_total_tokens" type="number" min="0" placeholder="不限" />
            </label>
            <label class="field">
              <span class="field__label">费用上限（USD）</span>
              <VaInput v-model="form.max_cost_usd" type="number" min="0" step="0.01" placeholder="不限" />
            </label>
          </div>
          <p class="page-sub muted hint">
            预算留空表示不限制，任一上限命中后剩余任务标记为 skipped。每任务重复 2–3 次可检测不稳定
            任务（成本按实际调用累计）。
          </p>
        </AppCollapse>
        <VaAlert
          v-if="selectedHealth && !selectedHealth.healthy"
          :title="`接入目标不可达：${selectedHealth.detail || '连接失败'}`"
          color="warning"
          border="left"
          class="block-gap"
        />
        <VaAlert v-if="tasksetError" :title="tasksetError" color="warning" border="left" class="block-gap" />
        <p v-else-if="!tasksets.length" class="muted hint">
          这个项目还没有任务集，先到「任务集」页生成或保存一份再回来评测。
        </p>
        <div class="form-actions">
          <VaButton
            class="ease-btn-primary"
            :loading="starting"
            :disabled="!form.taskset || !form.target"
            @click="startRun"
          >
            <AppIcon name="play" :size="16" />
            开始评测
          </VaButton>
          <VaButton
            preset="secondary"
            class="ease-btn-outline"
            @click="router.push({ path: '/tasksets', query: { project: props.id } })"
          >
            管理任务集
          </VaButton>
        </div>
      </div>
    </template>
    <LoadErrorState
      v-else-if="projectError"
      title="项目加载失败"
      :message="projectError"
      @retry="load"
    />
  </VaInnerLoading>

  <VaModal v-model="previewOpen" :title="preview.path" size="large" close-button hide-default-actions>
    <div v-if="preview.loading" class="muted">加载中…</div>
    <pre v-else class="diff-block surface-preview">{{ preview.text }}</pre>
    <div v-if="anchorsByPath[preview.path]?.length" class="anchor-list">
      <h3 class="anchor-list__title">锚点（{{ anchorsByPath[preview.path].length }}）</h3>
      <ul>
        <li v-for="anchor in anchorsByPath[preview.path]" :key="anchor.selector + anchor.line_start">
          <span class="mono">{{ anchorLabel(anchor) }}</span>
        </li>
      </ul>
    </div>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="previewOpen = false">关闭</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal
    v-model="targetModalOpen"
    :title="targetEditing ? '编辑接入目标' : '新增接入目标'"
    size="large"
    close-button
    hide-default-actions
  >
    <div class="target-form">
      <label class="field">
        <span class="field__label">名称</span>
        <VaInput v-model="targetForm.name" placeholder="live" />
      </label>
      <label class="field">
        <span class="field__label">类型</span>
        <VaSelect v-model="targetForm.type" :options="targetTypes" text-by="label" value-by="value" />
      </label>
      <label class="field field--wide">
        <span class="field__label">连接配置（JSON）</span>
        <VaTextarea v-model="targetForm.configText" autosize :min-rows="10" :max-rows="20" class="mono" />
      </label>
      <p class="page-sub muted field--wide">
        不要把 api_key 写进配置；用 api_key_env 指向服务端环境变量。
      </p>
    </div>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="targetModalOpen = false">取消</VaButton>
        <VaButton class="ease-btn-primary" :loading="targetSaving" @click="saveTarget">保存</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="deleteTargetOpen" title="删除接入目标" close-button hide-default-actions>
    <p>
      确定删除目标「<strong>{{ deleteTargetRow?.name }}</strong>」？已有评测记录的目标会被拒绝删除，以保留历史追溯。
    </p>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="deleteTargetOpen = false">取消</VaButton>
        <VaButton color="danger" :loading="deleteTargetLoading" @click="confirmDeleteTarget">删除</VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.detail-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px 32px;
  margin: 0;
}

.detail-grid dt {
  font-size: 12px;
  font-weight: 500;
  letter-spacing: 0;
  color: var(--ease-muted);
  margin-bottom: 4px;
}

.detail-grid dd {
  margin: 0;
  font-size: 14px;
  overflow-wrap: anywhere;
}

.cell-strong {
  font-weight: 500;
}

.hint {
  margin: 12px 0 0;
}

.panel-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.panel-heading .panel-title {
  margin: 0;
}

.row-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
}

.target-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.target-form .field--wide {
  grid-column: 1 / -1;
}

.yaml-example {
  max-width: 560px;
  margin: 12px auto 0;
  text-align: left;
}

.run-form {
  display: grid;
  grid-template-columns: minmax(200px, 1fr) minmax(280px, 2fr);
  gap: 16px;
}

.field {
  display: block;
}

.form-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.surface-preview {
  max-height: 62vh;
  overflow: auto;
}

.budget-form {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
  padding: 4px 0;
}

.anchor-list {
  margin-top: 16px;
  max-height: 220px;
  overflow: auto;
}

.anchor-list__title {
  font-size: 13px;
  font-weight: 600;
  margin: 0 0 8px;
}

.anchor-list ul {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 4px;
  font-size: 12px;
}

@media (max-width: 767px) {
  .detail-grid,
  .run-form,
  .target-form,
  .budget-form {
    grid-template-columns: 1fr;
  }
}
</style>
