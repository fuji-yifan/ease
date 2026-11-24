<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import DiffBlock from "../components/DiffBlock.vue";
import LoadErrorState from "../components/LoadErrorState.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  compareExperienceVersions,
  createExperience,
  deleteExperience,
  errorMessage,
  getExperienceVersion,
  listExperience,
  listExperienceVersions,
  mergeExperience,
  restoreExperience,
  updateExperience,
} from "../api";
import { useEaseStore } from "../stores/ease";
import type { ExperienceItem, ExperienceVersionCompare, ExperienceVersionInfo } from "../types";
import { formatDateShort, formatDateTime } from "../utils/datetime";

const route = useRoute();
const router = useRouter();
const toast = useAppToast();
const store = useEaseStore();

const items = ref<ExperienceItem[]>([]);
const query = ref("");
const projectFilter = ref(String(route.query.project_id ?? "all"));
const statusFilter = ref("all");
const kindFilter = ref("all");
const scopeFilter = ref("all");
const listLoading = ref(true);
const projectsError = ref("");
const selectedId = ref<number | null>(null);
let requestSeq = 0;

const categories = [
  { text: "提示词", value: "prompt" },
  { text: "安全", value: "safety" },
  { text: "工具调用", value: "tool_use" },
  { text: "效率", value: "efficiency" },
  { text: "可观测性", value: "observability" },
  { text: "能力接入", value: "capability" },
];
const kinds = [
  { text: "教训", value: "lesson" },
  { text: "规则", value: "rule" },
  { text: "反模式", value: "anti_pattern" },
  { text: "技能", value: "skill" },
];
const statuses = [
  { text: "草稿", value: "draft" },
  { text: "启用", value: "active" },
  { text: "已废弃", value: "deprecated" },
  { text: "已归档", value: "archived" },
];

const projectOptions = computed(() => [
  { text: "全部项目", value: "all" },
  ...store.projects.map((project) => ({ text: project.name, value: project.id })),
]);
const statusOptions = computed(() => [{ text: "全部状态", value: "all" }, ...statuses]);
const kindOptions = computed(() => [{ text: "全部类型", value: "all" }, ...kinds]);
const scopeOptions = [
  { text: "全部作用域", value: "all" },
  { text: "全局经验", value: "global" },
  { text: "项目经验", value: "project" },
];

const selected = computed(() => items.value.find((item) => item.id === selectedId.value) ?? null);

const form = ref({
  title: "",
  lesson: "",
  category: "prompt",
  kind: "lesson",
  status: "active",
  tags: "",
  confidence: 0.6,
  applicability: "",
});
const saving = ref(false);
const scopeBusy = ref(false);

const createVisible = ref(false);
const creating = ref(false);
const createForm = ref({
  project_id: "",
  title: "",
  lesson: "",
  category: "prompt",
  kind: "lesson",
  tags: "",
  confidence: 0.6,
  applicability: "",
});

const mergeVisible = ref(false);
const merging = ref(false);
const mergeTargetId = ref<number | null>(null);

const deleteVisible = ref(false);
const deleting = ref(false);
const deleteTarget = ref<ExperienceItem | null>(null);

const versions = ref<ExperienceVersionInfo[]>([]);
const versionsLoading = ref(false);
const versionsError = ref("");
const versionsExpanded = ref(true);
const snapshotVisible = ref(false);
const snapshotVersion = ref<Record<string, unknown> | null>(null);
const snapshotLabel = ref("");
const snapshotLoading = ref(false);
const compareVisible = ref(false);
const compareFrom = ref("");
const compareTo = ref("");
const compareResult = ref<ExperienceVersionCompare | null>(null);
const compareLoading = ref(false);
const restoring = ref(false);

const mergeOptions = computed(() =>
  items.value
    .filter((item) => item.id !== selectedId.value && item.project_id === selected.value?.project_id)
    .map((item) => ({ text: `#${item.id} ${item.title}`, value: item.id })),
);

watch(
  () => route.query.project_id,
  (value) => {
    const id = String(value ?? "all");
    if (id !== projectFilter.value) projectFilter.value = id;
  },
);

watch(projectFilter, (value) => {
  const current = String(route.query.project_id ?? "all");
  if (value !== current) {
    router.replace({ path: "/experience", query: value === "all" ? {} : { project_id: value } });
  }
  load();
});

watch([statusFilter, kindFilter, scopeFilter], load);

watch(selectedId, () => {
  resetForm(selected.value);
  versions.value = [];
  loadVersions();
});

onMounted(async () => {
  await loadProjects();
  load();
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

async function load() {
  const seq = ++requestSeq;
  listLoading.value = true;
  try {
    const rows = await listExperience({
      project_id: projectFilter.value === "all" ? undefined : projectFilter.value,
      q: query.value.trim(),
      status: statusFilter.value,
      kind: kindFilter.value,
      scope: scopeFilter.value,
    });
    if (seq !== requestSeq) return;
    items.value = rows;
    if (!rows.some((item) => item.id === selectedId.value)) {
      selectedId.value = rows[0]?.id ?? null;
    }
  } catch (error) {
    if (seq === requestSeq) toast.error(errorMessage(error));
  } finally {
    if (seq === requestSeq) listLoading.value = false;
  }
}

function resetForm(item: ExperienceItem | null) {
  if (!item) {
    form.value = {
      title: "",
      lesson: "",
      category: "prompt",
      kind: "lesson",
      status: "active",
      tags: "",
      confidence: 0.6,
      applicability: "",
    };
    return;
  }
  form.value = {
    title: item.title,
    lesson: item.lesson,
    category: item.category || "prompt",
    kind: item.kind || "lesson",
    status: item.status || "active",
    tags: (item.tags ?? []).join(", "),
    confidence: item.confidence ?? 0.6,
    applicability: item.applicability ?? "",
  };
}

function parseTags(value: string): string[] {
  return value
    .split(/[,，]/)
    .map((tag) => tag.trim())
    .filter(Boolean);
}

async function saveSelected() {
  const item = selected.value;
  if (!item) return;
  if (!form.value.title.trim() || !form.value.lesson.trim()) {
    toast.error("标题和经验教训不能为空");
    return;
  }
  saving.value = true;
  try {
    const updated = await updateExperience(item.id, {
      title: form.value.title.trim(),
      lesson: form.value.lesson.trim(),
      category: form.value.category,
      kind: form.value.kind,
      status: form.value.status,
      tags: parseTags(form.value.tags),
      confidence: form.value.confidence,
      applicability: form.value.applicability.trim(),
    });
    replaceItem(updated);
    resetForm(updated);
    await loadVersions();
    toast.success("经验已保存");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    saving.value = false;
  }
}

const versionOptions = computed(() =>
  versions.value.map((item) => ({ text: `v${item.version} · ${item.source_label}`, value: item.id })),
);

function versionTime(createdAt: string | undefined | null): string {
  return createdAt ? formatDateTime(createdAt) : "—";
}

async function loadVersions() {
  const id = selectedId.value;
  if (id == null) return;
  versionsLoading.value = true;
  versionsError.value = "";
  try {
    versions.value = (await listExperienceVersions(id)).versions;
    if (!versions.value.some((item) => item.is_current)) {
      versions.value.forEach((item) => {
        if (item.version === Math.max(...versions.value.map((entry) => entry.version))) item.is_current = true;
      });
    }
  } catch (error) {
    versionsError.value = errorMessage(error);
  } finally {
    versionsLoading.value = false;
  }
}

async function openSnapshot(version: ExperienceVersionInfo) {
  const id = selectedId.value;
  if (id == null) return;
  snapshotLoading.value = true;
  snapshotLabel.value = `v${version.version} · ${version.source_label}`;
  snapshotVersion.value = null;
  snapshotVisible.value = true;
  try {
    const detail = await getExperienceVersion(id, version.id);
    snapshotVersion.value = detail.content;
  } catch (error) {
    toast.error(errorMessage(error));
    snapshotVisible.value = false;
  } finally {
    snapshotLoading.value = false;
  }
}

async function openCompare(fromId: string, toId?: string) {
  const id = selectedId.value;
  if (id == null) return;
  compareFrom.value = fromId;
  compareTo.value = toId ?? "current";
  compareResult.value = null;
  compareVisible.value = true;
  compareLoading.value = true;
  try {
    compareResult.value = await compareExperienceVersions(id, compareFrom.value, compareTo.value);
  } catch (error) {
    toast.error(errorMessage(error));
    compareVisible.value = false;
  } finally {
    compareLoading.value = false;
  }
}

async function confirmRestore(version: ExperienceVersionInfo) {
  const id = selectedId.value;
  if (id == null || version.is_current) return;
  if (!window.confirm(`确定把这条经验恢复到 v${version.version}（${version.source_label}）吗？`)) return;
  restoring.value = true;
  try {
    const updated = await restoreExperience(id, version.id);
    replaceItem(updated);
    resetForm(updated);
    await loadVersions();
    toast.success("已恢复到此版本");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    restoring.value = false;
  }
}

async function toggleScope() {
  const item = selected.value;
  if (!item) return;
  const next = item.scope === "global" ? "project" : "global";
  scopeBusy.value = true;
  try {
    const updated = await updateExperience(item.id, { scope: next });
    replaceItem(updated);
    await loadVersions();
    toast.success(next === "global" ? "已提升为全局经验" : "已转为项目经验");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    scopeBusy.value = false;
  }
}

function replaceItem(updated: ExperienceItem) {
  const index = items.value.findIndex((item) => item.id === updated.id);
  if (index >= 0) items.value.splice(index, 1, updated);
}

function openCreate() {
  createForm.value = {
    project_id:
      projectFilter.value !== "all" ? projectFilter.value : store.projects[0]?.id ?? "",
    title: "",
    lesson: "",
    category: "prompt",
    kind: "lesson",
    tags: "",
    confidence: 0.6,
    applicability: "",
  };
  createVisible.value = true;
}

async function confirmCreate() {
  if (!createForm.value.project_id) {
    toast.error("请选择项目");
    return;
  }
  if (!createForm.value.title.trim() || !createForm.value.lesson.trim()) {
    toast.error("标题和经验教训不能为空");
    return;
  }
  creating.value = true;
  try {
    const created = await createExperience({
      project_id: createForm.value.project_id,
      title: createForm.value.title.trim(),
      lesson: createForm.value.lesson.trim(),
      category: createForm.value.category,
      kind: createForm.value.kind,
      status: "active",
      tags: parseTags(createForm.value.tags),
      confidence: createForm.value.confidence,
      applicability: createForm.value.applicability.trim(),
    });
    createVisible.value = false;
    projectFilter.value = created.project_id;
    statusFilter.value = "all";
    kindFilter.value = "all";
    query.value = "";
    await load();
    selectedId.value = created.id;
    toast.success("经验已创建");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    creating.value = false;
  }
}

function openMerge() {
  mergeTargetId.value = mergeOptions.value[0]?.value ?? null;
  mergeVisible.value = true;
}

async function confirmMerge() {
  const item = selected.value;
  const target = mergeTargetId.value;
  if (!item || !target) return;
  merging.value = true;
  try {
    const merged = await mergeExperience(item.id, target);
    mergeVisible.value = false;
    await load();
    selectedId.value = merged.id;
    toast.success("已合并重复经验");
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    merging.value = false;
  }
}

function openDelete() {
  deleteTarget.value = selected.value;
  deleteVisible.value = true;
}

async function confirmDelete() {
  const item = deleteTarget.value;
  if (!item) return;
  deleting.value = true;
  try {
    await deleteExperience(item.id);
    deleteVisible.value = false;
    toast.success("经验已删除");
    await load();
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    deleting.value = false;
  }
}

function statusLabel(status: string): string {
  return statuses.find((item) => item.value === status)?.text ?? status;
}

function statusTone(status: string): "success" | "warning" | "secondary" | "info" {
  if (status === "active") return "success";
  if (status === "deprecated") return "warning";
  if (status === "archived") return "secondary";
  return "info";
}

function kindLabel(kind: string): string {
  return kinds.find((item) => item.value === kind)?.text ?? kind;
}

function categoryLabel(category: string): string {
  return categories.find((item) => item.value === category)?.text ?? category;
}

function evidenceRows(item: ExperienceItem | null): { task: string; check: string; expected: string; observed: string }[] {
  if (!item) return [];
  return (item.evidence ?? [])
    .filter((entry): entry is Record<string, unknown> => typeof entry === "object" && entry !== null)
    .map((entry) => ({
      task: String(entry.task ?? entry.merged_from ?? "—"),
      check: String(entry.check ?? entry.title ?? entry.verification ?? "—"),
      expected: String(entry.expected ?? "—"),
      observed: String(entry.observed ?? "—"),
    }));
}

function openRun(id: string) {
  router.push(`/runs/${id}`);
}

const comparisonSummary = computed(() => compareResult.value?.summary.changed_fields ?? []);

function fieldText(value: unknown): string {
  if (Array.isArray(value)) return value.join(", ");
  if (value == null || value === "") return "—";
  return String(value);
}
</script>

<template>
  <AppPageHeader
    title="经验库"
    subtitle="影子验证通过或被导出的候选会沉淀为经验；手工整理的经验与候选经验统一管理，启用中的经验会参与后续 RAG 消融对比。"
  >
    <template #actions>
      <VaButton class="ease-btn-primary" @click="openCreate">
        <AppIcon name="plus" :size="16" />
        新建经验
      </VaButton>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="listLoading" @click="load">
        <AppIcon name="refresh" :size="16" />
        刷新
      </VaButton>
    </template>
  </AppPageHeader>

  <div v-if="!store.projects.length" class="panel">
    <LoadErrorState
      v-if="projectsError"
      :message="projectsError"
      title="项目列表加载失败"
      :loading="store.loading"
      @retry="loadProjects(true)"
    />
    <AppEmptyState
      v-else
      icon="projects"
      title="还没有接入项目"
      description="经验按项目归集，请先在「项目」页接入一个本地 agent 项目。"
    >
      <template #actions>
        <VaButton class="ease-btn-primary" @click="router.push('/projects')">去接入项目</VaButton>
      </template>
    </AppEmptyState>
  </div>

  <div v-else class="panel exp-shell">
    <div class="exp-toolbar">
      <VaSelect
        v-model="projectFilter"
        :options="projectOptions"
        text-by="text"
        value-by="value"
        class="scope-select"
      />
      <VaSelect
        v-model="statusFilter"
        :options="statusOptions"
        text-by="text"
        value-by="value"
        class="status-select"
      />
      <VaSelect
        v-model="kindFilter"
        :options="kindOptions"
        text-by="text"
        value-by="value"
        class="kind-select"
      />
      <VaSelect
        v-model="scopeFilter"
        :options="scopeOptions"
        text-by="text"
        value-by="value"
        class="scope-filter"
      />
      <div class="search-group">
        <VaInput
          v-model="query"
          placeholder="按标题或教训检索经验"
          clearable
          class="search-input"
          @keyup.enter="load"
          @clear="load"
        />
        <VaButton class="ease-btn-primary" @click="load">
          <AppIcon name="search" :size="16" />
          检索
        </VaButton>
      </div>
    </div>

    <VaInnerLoading :loading="listLoading">
      <div class="exp-layout">
        <aside class="exp-list" aria-label="经验列表">
          <p v-if="!items.length" class="list-hint muted">还没有匹配的经验</p>
          <div class="exp-items">
            <button
              v-for="item in items"
              :key="item.id"
              type="button"
              class="exp-item"
              :class="{ 'exp-item--active': item.id === selectedId }"
              @click="selectedId = item.id"
            >
              <span class="item-title">{{ item.title }}</span>
              <span class="item-meta">
                <StatusChip :label="statusLabel(item.status)" :tone="statusTone(item.status)" />
                <StatusChip v-if="item.scope === 'global'" label="全局" tone="primary" />
                <span class="item-project">{{ item.project_name ?? item.project_id }}</span>
                <span v-if="item.tags?.length" class="item-tag">#{{ item.tags[0] }}</span>
                <span class="item-time">{{ formatDateShort(item.updated_at) }}</span>
              </span>
            </button>
          </div>
        </aside>

        <section class="exp-detail">
          <template v-if="selected">
            <header class="detail-head">
              <div class="detail-heading">
                <h2 class="detail-title">{{ selected.title }}</h2>
                <div class="meta-row">
                  <span>{{ selected.project_name ?? selected.project_id }}</span>
                  <span>{{ selected.scope === "global" ? "全局经验" : "项目经验" }}</span>
                  <span>{{ kindLabel(selected.kind) }} · {{ categoryLabel(selected.category) }}</span>
                  <span>置信度 {{ selected.confidence.toFixed(2) }}</span>
                  <span>
                    有效性
                    {{
                      selected.usage_count
                        ? `${selected.success_count}/${selected.usage_count}`
                        : "暂无使用"
                    }}
                  </span>
                  <span>更新于 {{ formatDateTime(selected.updated_at) }}</span>
                </div>
              </div>
              <div class="detail-actions">
                <VaButton
                  preset="plain"
                  class="ease-btn-text"
                  :loading="scopeBusy"
                  @click="toggleScope"
                >
                  {{ selected.scope === "global" ? "转为项目经验" : "提升为全局" }}
                </VaButton>
                <VaButton
                  v-if="mergeOptions.length"
                  preset="plain"
                  class="ease-btn-text"
                  @click="openMerge"
                >
                  合并重复项
                </VaButton>
                <VaButton preset="plain" class="ease-btn-text ease-btn-danger" @click="openDelete">
                  删除
                </VaButton>
              </div>
            </header>

            <div class="detail-form">
              <label class="field field--full">
                <span class="field__label">标题</span>
                <VaInput v-model="form.title" />
              </label>
              <label class="field">
                <span class="field__label">类别</span>
                <VaSelect v-model="form.category" :options="categories" text-by="text" value-by="value" />
              </label>
              <label class="field">
                <span class="field__label">类型</span>
                <VaSelect v-model="form.kind" :options="kinds" text-by="text" value-by="value" />
              </label>
              <label class="field">
                <span class="field__label">状态</span>
                <VaSelect v-model="form.status" :options="statuses" text-by="text" value-by="value" />
              </label>
              <label class="field">
                <span class="field__label">置信度（0–1）</span>
                <VaInput
                  :model-value="form.confidence"
                  type="number"
                  min="0"
                  max="1"
                  step="0.05"
                  @update:model-value="(value) => (form.confidence = Number(value) || 0)"
                />
              </label>
              <label class="field field--full">
                <span class="field__label">标签（逗号分隔）</span>
                <VaInput v-model="form.tags" placeholder="例如：提示词, 登录场景" />
              </label>
              <label class="field field--full">
                <span class="field__label">适用条件</span>
                <VaInput v-model="form.applicability" placeholder="什么时候该用这条经验" />
              </label>
              <label class="field field--full">
                <span class="field__label">经验教训</span>
                <VaTextarea v-model="form.lesson" autosize :min-rows="4" :max-rows="12" />
              </label>
              <div class="form-actions">
                <VaButton class="ease-btn-primary" :loading="saving" @click="saveSelected">
                  保存修改
                </VaButton>
              </div>
            </div>

            <section class="detail-section">
              <div class="section-head">
                <h3 class="section-title">证据与来源</h3>
              </div>
              <div class="source-row">
                <span v-if="selected.source_run_id">
                  来源运行：
                  <button type="button" class="link-btn" @click="openRun(selected.source_run_id)">
                    {{ selected.source_run_id }}
                  </button>
                </span>
                <span v-if="selected.source_candidate_id" class="mono">
                  候选 {{ selected.source_candidate_id }}
                </span>
                <span v-if="selected.source_change_id" class="mono">
                  变更 {{ selected.source_change_id }}
                </span>
                <span v-if="selected.usage_count">
                  被引用 {{ selected.usage_count }} 次 · 成功 {{ selected.success_count }} 次
                </span>
              </div>
              <div v-if="evidenceRows(selected).length" class="table-wrap evidence-table">
                <VaDataTable
                  class="ease-table"
                  :items="evidenceRows(selected)"
                  :columns="[
                    { key: 'task', label: '任务' },
                    { key: 'check', label: '检查项' },
                    { key: 'expected', label: '期望' },
                    { key: 'observed', label: '观测' },
                  ]"
                />
              </div>
              <p v-else class="muted empty-evidence">这条经验还没有证据记录。</p>
            </section>

            <section class="detail-section">
              <button type="button" class="section-head section-head--toggle" @click="versionsExpanded = !versionsExpanded">
                <h3 class="section-title">
                  修订历史
                  <span v-if="versions.length" class="version-count">{{ versions.length }}</span>
                </h3>
                <AppIcon :name="versionsExpanded ? 'chevron-up' : 'chevron-down'" :size="16" />
              </button>
              <template v-if="versionsExpanded">
                <p v-if="versionsLoading" class="muted">加载中…</p>
                <p v-else-if="versionsError" class="muted">{{ versionsError }}</p>
                <p v-else-if="!versions.length" class="muted">这条经验还没有修订记录。</p>
                <div v-else class="version-list">
                  <div
                    v-for="version in versions"
                    :key="version.id"
                    class="version-row"
                    :class="{ 'version-row--current': version.is_current }"
                  >
                    <div class="version-main">
                      <StatusChip
                        :label="`v${version.version}`"
                        :tone="version.is_current ? 'success' : 'secondary'"
                      />
                      <span v-if="version.is_current" class="version-current">当前</span>
                      <span class="muted">{{ version.source_label }} · {{ versionTime(version.created_at) }}</span>
                    </div>
                    <div class="version-actions">
                      <VaButton preset="plain" class="ease-btn-text" @click="openSnapshot(version)">查看</VaButton>
                      <VaButton preset="plain" class="ease-btn-text" @click="openCompare(version.id)">对比当前</VaButton>
                      <VaButton
                        v-if="!version.is_current"
                        preset="plain"
                        class="ease-btn-text ease-btn-danger"
                        :loading="restoring"
                        @click="confirmRestore(version)"
                      >
                        恢复
                      </VaButton>
                    </div>
                  </div>
                </div>
              </template>
            </section>
          </template>

          <AppEmptyState
            v-else
            icon="experience"
            title="选择一条经验"
            description="从左侧选择经验查看或编辑；也可以新建一条手工经验。"
          />
        </section>
      </div>
    </VaInnerLoading>
  </div>

  <VaModal v-model="createVisible" title="新建经验" size="large" close-button hide-default-actions>
    <div class="create-grid">
      <label class="field">
        <span class="field__label">项目</span>
        <VaSelect v-model="createForm.project_id" :options="store.projects" text-by="name" value-by="id" placeholder="选择项目" />
      </label>
      <label class="field">
        <span class="field__label">类别</span>
        <VaSelect v-model="createForm.category" :options="categories" text-by="text" value-by="value" />
      </label>
      <label class="field">
        <span class="field__label">类型</span>
        <VaSelect v-model="createForm.kind" :options="kinds" text-by="text" value-by="value" />
      </label>
      <label class="field">
        <span class="field__label">置信度（0–1）</span>
        <VaInput
          :model-value="createForm.confidence"
          type="number"
          min="0"
          max="1"
          step="0.05"
          @update:model-value="(value) => (createForm.confidence = Number(value) || 0)"
        />
      </label>
    </div>
    <label class="field">
      <span class="field__label">标题</span>
      <VaInput v-model="createForm.title" placeholder="一句话概括这条经验" />
    </label>
    <label class="field">
      <span class="field__label">标签（逗号分隔）</span>
      <VaInput v-model="createForm.tags" placeholder="例如：提示词, 登录场景" />
    </label>
    <label class="field">
      <span class="field__label">适用条件</span>
      <VaInput v-model="createForm.applicability" placeholder="什么时候该用这条经验" />
    </label>
    <label class="field">
      <span class="field__label">经验教训</span>
      <VaTextarea v-model="createForm.lesson" autosize :min-rows="4" :max-rows="12" />
    </label>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="creating" @click="createVisible = false">
          取消
        </VaButton>
        <VaButton class="ease-btn-primary" :loading="creating" @click="confirmCreate">创建经验</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="mergeVisible" title="合并重复经验" close-button hide-default-actions>
    <p class="modal-note muted">
      把这条经验的教训、标签与证据合并到另一条，原条目会被删除。
    </p>
    <label class="field">
      <span class="field__label">合并到</span>
      <VaSelect
        v-model="mergeTargetId"
        :options="mergeOptions"
        text-by="text"
        value-by="value"
        placeholder="选择目标经验"
      />
    </label>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="merging" @click="mergeVisible = false">
          取消
        </VaButton>
        <VaButton class="ease-btn-primary" :loading="merging" @click="confirmMerge">确认合并</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="deleteVisible" title="删除经验" close-button hide-default-actions>
    <VaAlert color="danger" border="left" title="删除后不可恢复" class="block-gap">
      「{{ deleteTarget?.title }}」会从经验库中移除，已有评测运行记录不受影响。
    </VaAlert>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" :disabled="deleting" @click="deleteVisible = false">
          取消
        </VaButton>
        <VaButton class="ease-btn-primary" :loading="deleting" @click="confirmDelete">确认删除</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="snapshotVisible" :title="`快照 ${snapshotLabel}`" close-button hide-default-actions>
    <p v-if="snapshotLoading" class="muted">加载中…</p>
    <div v-else-if="snapshotVersion" class="snapshot-grid">
      <div class="field">
        <span class="field__label">标题</span>
        <div class="snapshot-value">{{ snapshotVersion.title ?? "—" }}</div>
      </div>
      <div class="field">
        <span class="field__label">类别</span>
        <div class="snapshot-value">{{ snapshotVersion.category ?? "—" }}</div>
      </div>
      <div class="field">
        <span class="field__label">类型</span>
        <div class="snapshot-value">{{ snapshotVersion.kind ?? "—" }}</div>
      </div>
      <div class="field">
        <span class="field__label">状态</span>
        <div class="snapshot-value">{{ snapshotVersion.status ?? "—" }}</div>
      </div>
      <div class="field">
        <span class="field__label">置信度</span>
        <div class="snapshot-value">{{ snapshotVersion.confidence ?? "—" }}</div>
      </div>
      <div class="field">
        <span class="field__label">作用域</span>
        <div class="snapshot-value">{{ snapshotVersion.scope ?? "—" }}</div>
      </div>
      <div class="field field--full">
        <span class="field__label">标签</span>
        <div class="snapshot-value">{{ Array.isArray(snapshotVersion.tags) ? snapshotVersion.tags.join(", ") : (snapshotVersion.tags ?? "—") }}</div>
      </div>
      <div class="field field--full">
        <span class="field__label">适用条件</span>
        <div class="snapshot-value">{{ snapshotVersion.applicability ?? "—" }}</div>
      </div>
      <div class="field field--full">
        <span class="field__label">经验教训</span>
        <div class="snapshot-value">{{ snapshotVersion.lesson ?? "—" }}</div>
      </div>
    </div>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="snapshotVisible = false">关闭</VaButton>
      </div>
    </template>
  </VaModal>

  <VaModal v-model="compareVisible" title="版本对比" size="large" close-button hide-default-actions>
    <div v-if="compareLoading" class="muted compare-loading">对比中…</div>
    <template v-else-if="compareResult">
      <div class="compare-meta">
        <span>
          从 {{ compareResult.from.label }}（{{ compareResult.from.source }}）对比到
          {{ compareResult.to.label }}（{{ compareResult.to.source }}）
        </span>
        <span v-if="comparisonSummary.length" class="changed-label">变更字段：{{ comparisonSummary.join("、") }}</span>
        <span v-else class="muted">两个版本内容一致</span>
      </div>
      <div v-if="compareResult.fields.length" class="compare-fields">
        <div v-for="entry in compareResult.fields" :key="entry.field" class="compare-field">
          <span class="compare-field__label">{{ entry.label }}</span>
          <div class="compare-field__row">
            <div class="compare-cell compare-cell--old"><span class="muted">旧</span>{{ fieldText(entry.from) }}</div>
            <div class="compare-cell compare-cell--new"><span class="muted">新</span>{{ fieldText(entry.to) }}</div>
          </div>
        </div>
      </div>
      <p v-if="compareResult.unified" class="compare-unified-label muted">行级差异</p>
      <DiffBlock v-if="compareResult.unified" :diff="compareResult.unified" max-height="300px" />
    </template>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="compareVisible = false">关闭</VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.field {
  display: block;
}

.exp-shell {
  padding: 0;
  overflow: hidden;
}

.exp-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--ease-line);
}

.scope-select {
  width: 180px;
}

.status-select,
.kind-select {
  width: 140px;
}

.scope-filter {
  width: 140px;
}

.search-group {
  display: flex;
  flex: 1 1 340px;
  gap: 8px;
  min-width: 0;
}

.search-input {
  flex: 1;
  min-width: 0;
}

.exp-layout {
  display: grid;
  grid-template-columns: 320px minmax(0, 1fr);
  min-height: 560px;
}

.exp-list {
  min-width: 0;
  padding: 16px;
  border-right: 1px solid var(--ease-line);
  background: var(--ease-surface-alt);
}

.list-hint {
  margin: 8px 4px;
  font-size: 13px;
}

.exp-items {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.exp-item {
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

.exp-item:hover {
  background: var(--ease-hover);
}

.exp-item--active {
  background: var(--ease-surface);
  border-color: var(--ease-line-strong);
  box-shadow: var(--ease-shadow);
}

.item-title {
  display: -webkit-box;
  overflow: hidden;
  color: var(--ease-ink);
  font-size: 14px;
  font-weight: 600;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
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

.item-project {
  overflow: hidden;
  max-width: 120px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.item-tag {
  color: var(--ease-accent-ink);
}

.item-time {
  margin-left: auto;
}

.exp-detail {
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
  overflow-wrap: anywhere;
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

.detail-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  margin-top: 20px;
}

.field--full {
  grid-column: 1 / -1;
}

.form-actions {
  grid-column: 1 / -1;
  display: flex;
  justify-content: flex-end;
}

.detail-section {
  margin-top: 24px;
  padding-top: 20px;
  border-top: 1px solid var(--ease-line);
}

.section-head {
  margin-bottom: 12px;
}

.section-title {
  margin: 0;
  color: var(--ease-ink);
  font-size: 15px;
  font-weight: 600;
}

.source-row {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 12px;
  color: var(--ease-muted);
  font-size: 13px;
  overflow-wrap: anywhere;
}

.link-btn {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--ease-accent-ink);
  font: inherit;
  cursor: pointer;
}

.link-btn:hover {
  text-decoration: underline;
}

.section-head--toggle {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--ease-ink);
  cursor: pointer;
  text-align: left;
}

.version-count {
  display: inline-flex;
  margin-left: 6px;
  min-width: 20px;
  height: 20px;
  align-items: center;
  justify-content: center;
  padding: 0 6px;
  border-radius: 10px;
  background: var(--ease-surface-muted);
  color: var(--ease-muted);
  font-size: 12px;
  font-weight: 600;
}

.version-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.version-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 10px;
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-md);
  background: var(--ease-surface);
}

.version-row--current {
  border-color: color-mix(in srgb, var(--ease-accent) 40%, var(--ease-line));
}

.version-main {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
  font-size: 13px;
}

.version-current {
  color: var(--ease-accent-ink);
  font-size: 12px;
  font-weight: 600;
}

.version-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.snapshot-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.snapshot-value {
  padding: 6px 8px;
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-sm);
  background: var(--ease-surface-alt);
  font-size: 13px;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.compare-loading {
  padding: 12px 0;
}

.compare-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  align-items: center;
  margin-bottom: 12px;
  font-size: 13px;
}

.changed-label {
  color: var(--ease-accent-ink);
}

.compare-fields {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.compare-field {
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-md);
  padding: 8px 10px;
}

.compare-field__label {
  display: block;
  margin-bottom: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--ease-muted);
}

.compare-field__row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.compare-cell {
  padding: 6px 8px;
  border-radius: var(--ease-radius-sm);
  font-size: 13px;
  overflow-wrap: anywhere;
}

.compare-cell--old {
  background: color-mix(in srgb, var(--ease-danger-soft, #fff5f5) 60%, var(--ease-surface-alt));
}

.compare-cell--new {
  background: color-mix(in srgb, var(--ease-success-soft, #f0fff4) 60%, var(--ease-surface-alt));
}

.compare-unified-label {
  margin: 12px 0 6px;
  font-size: 13px;
}

.evidence-table {
  max-width: 100%;
  overflow-x: auto;
}

.empty-evidence {
  margin: 0;
  font-size: 13px;
}

.create-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 14px;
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
  .exp-layout {
    grid-template-columns: 1fr;
  }

  .exp-list {
    border-right: 0;
    border-bottom: 1px solid var(--ease-line);
  }

  .exp-items {
    flex-direction: row;
    gap: 8px;
    overflow-x: auto;
    padding-bottom: 4px;
  }

  .exp-item {
    flex: 0 0 auto;
    width: 260px;
  }
}

@media (max-width: 767px) {
  .scope-select,
  .status-select,
  .kind-select,
  .scope-filter {
    flex: 1 1 140px;
    width: auto;
  }

  .version-row {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }

  .snapshot-grid,
  .compare-field__row {
    grid-template-columns: 1fr;
  }

  .search-group {
    flex: 1 1 100%;
  }

  .exp-detail {
    padding: 16px;
  }

  .detail-form,
  .create-grid {
    grid-template-columns: 1fr;
  }

  .detail-head {
    flex-direction: column;
  }
}
</style>
