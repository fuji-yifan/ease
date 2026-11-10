<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  createRun,
  deleteTaskset,
  errorMessage,
  generateTaskset,
  listTasksets,
  previewTaskset,
  renameTaskset,
  saveTaskset,
} from "../api";
import { useEaseStore } from "../stores/ease";
import type { TasksetDraft, TasksetEntry, TasksetPreview } from "../types";

const store = useEaseStore();
const route = useRoute();
const router = useRouter();
const toast = useAppToast();

const projectId = ref("");
const tasksets = ref<TasksetEntry[]>([]);
const selectedPath = ref("");
const listLoading = ref(false);
const previewLoading = ref(false);
const preview = ref<TasksetPreview | null>(null);
const starting = ref(false);
const form = reactive({ target: "" });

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

const selectedProject = computed(() => store.projectById(projectId.value) ?? null);
const selectedEntry = computed(
  () => tasksets.value.find((item) => item.path === selectedPath.value) ?? null,
);

const taskColumns = [
  { key: "id", label: "ID", width: 130 },
  { key: "input", label: "输入" },
  { key: "assertions", label: "断言" },
];

const tasksetColumns = [
  { key: "name", label: "任务集" },
  { key: "count", label: "任务数", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
  { key: "updated_at", label: "更新时间", width: 180 },
  { key: "actions", label: "操作", width: 240, thAlign: "right" as const, tdAlign: "right" as const },
];

const modeOptions = [
  { text: "规则生成（离线）", value: "rules" },
  { text: "规则 + LLM（有 key 才用）", value: "auto" },
  { text: "仅 LLM", value: "llm" },
];

onMounted(async () => {
  try {
    await store.loadProjects();
  } catch (error) {
    toast.error(errorMessage(error));
  }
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
});

function onProjectChange(value: string) {
  projectId.value = value;
  store.rememberProject(value);
  form.target = selectedProject.value?.targets[0]?.name ?? "";
  selectedPath.value = "";
  preview.value = null;
  if (value) loadTasksets();
}

async function loadTasksets(preferredPath = "") {
  const id = projectId.value;
  if (!id) {
    tasksets.value = [];
    selectedPath.value = "";
    preview.value = null;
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
  if (!path) {
    preview.value = null;
    return;
  }
  store.rememberProjectTaskset(projectId.value, path);
  previewLoading.value = true;
  try {
    preview.value = await previewTaskset(path);
    if (preview.value.errors.length) {
      toast.warning(`有 ${preview.value.errors.length} 行无法解析`);
    }
  } catch (error) {
    preview.value = null;
    toast.error(errorMessage(error));
  } finally {
    previewLoading.value = false;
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
    if (draft.value.warnings.length) toast.warning(draft.value.warnings.join("；"));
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

function formatTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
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
</script>

<template>
  <AppPageHeader
    title="任务集"
    subtitle="按项目维护多个任务集：选择、预览、重命名或删除，然后直接开始评测。"
  >
    <template #actions>
      <VaButton class="ease-btn-primary" :disabled="!store.projects.length" @click="openGenerator">
        <AppIcon name="plus" :size="16" />
        生成任务集
      </VaButton>
    </template>
  </AppPageHeader>

  <div v-if="!store.projects.length" class="panel">
    <AppEmptyState
      icon="projects"
      title="还没有接入项目"
      description="任务集按项目归档，请先在「项目」页接入一个本地 agent 项目。"
    >
      <template #actions>
        <VaButton class="ease-btn-primary" @click="router.push('/projects')">去接入项目</VaButton>
      </template>
    </AppEmptyState>
  </div>

  <template v-else>
    <div class="panel">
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
      <p v-if="selectedEntry" class="muted path-line">
        当前任务集 · <span class="mono">{{ selectedEntry.path }}</span>
      </p>
    </div>

    <VaInnerLoading :loading="listLoading">
      <div class="panel">
        <h2 class="panel-title">任务集库</h2>
        <AppEmptyState
          v-if="!tasksets.length"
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

        <div v-else class="table-wrap">
          <VaDataTable class="ease-table" :items="tasksets" :columns="tasksetColumns" hoverable>
            <template #cell(name)="{ rowData }">
              <div class="name-cell">
                <span class="mono">{{ rowData.name }}</span>
                <StatusChip v-if="rowData.path === selectedPath" label="当前" tone="success" />
              </div>
            </template>
            <template #cell(count)="{ rowData }">{{ rowData.count }}</template>
            <template #cell(updated_at)="{ rowData }">{{ formatTime(rowData.updated_at) }}</template>
            <template #cell(actions)="{ rowData }">
              <div class="row-actions">
                <VaButton
                  size="small"
                  preset="plain"
                  class="ease-btn-text"
                  :loading="previewLoading && rowData.path === selectedPath"
                  @click="selectTaskset(rowData.path)"
                >
                  预览
                </VaButton>
                <VaButton size="small" preset="plain" class="ease-btn-text" @click="openRename(rowData)">
                  重命名
                </VaButton>
                <VaButton size="small" preset="plain" class="ease-btn-text ease-btn-danger" @click="openDelete(rowData)">
                  删除
                </VaButton>
              </div>
            </template>
          </VaDataTable>
        </div>
      </div>
    </VaInnerLoading>

    <div v-if="selectedEntry" class="panel">
      <div class="preview-head">
        <h2 class="panel-title tight">任务清单 · {{ selectedEntry.name }}</h2>
        <span v-if="preview" class="muted preview-meta">{{ preview.count }} 条任务</span>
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
        <div v-if="preview?.tasks.length" class="table-wrap">
          <VaDataTable class="ease-table" :items="preview.tasks" :columns="taskColumns" hoverable>
            <template #cell(id)="{ rowData }">
              <span class="mono">{{ rowData.id ?? "unnamed" }}</span>
            </template>
            <template #cell(input)="{ rowData }">{{ inputPreview(rowData) }}</template>
            <template #cell(assertions)="{ rowData }">
              <span class="mono muted">{{ assertionSummary(rowData) }}</span>
            </template>
          </VaDataTable>
        </div>
        <p v-else-if="!previewLoading" class="muted">这个任务集没有可解析的任务。</p>
      </VaInnerLoading>
    </div>

    <div v-if="selectedEntry" class="panel">
      <h2 class="panel-title">用这个任务集开始评测</h2>
      <div class="run-form">
        <label class="field">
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
        <div class="field field--action">
          <VaButton
            class="ease-btn-primary"
            :loading="starting"
            :disabled="!preview?.count || !form.target"
            @click="startRun"
          >
            <AppIcon name="play" :size="16" />
            开始评测
          </VaButton>
        </div>
      </div>
    </div>
  </template>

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
      title="LLM 模式会把项目的 prompt / README 片段发送到外部 API，仅在你明确同意时使用。"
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
      当前：<span class="mono">{{ renameTarget?.name }}</span>。历史评测记录仍保留原路径。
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
</template>

<style scoped>
.field {
  display: block;
}

.taskset-toolbar {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
}

.field--project {
  flex: 1;
  max-width: 420px;
}

.toolbar-actions {
  display: flex;
  gap: 8px;
}

.path-line {
  margin: 12px 0 0;
  font-size: 14px;
  word-break: break-all;
}

.name-cell {
  display: flex;
  align-items: center;
  gap: 8px;
}

.row-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
}

.preview-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.panel-title.tight {
  margin-bottom: 0;
}

.preview-meta {
  font-size: 12px;
}

.run-form {
  display: grid;
  grid-template-columns: minmax(180px, 1fr) auto;
  gap: 16px;
  align-items: end;
}

.field--action {
  padding-bottom: 1px;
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

@media (max-width: 767px) {
  .taskset-toolbar {
    flex-direction: column;
    align-items: stretch;
  }

  .field--project {
    max-width: none;
  }

  .run-form,
  .gen-head {
    grid-template-columns: 1fr;
  }
}
</style>
