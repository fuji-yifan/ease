<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { useBreakpoint } from "vuestic-ui";

import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import LoadErrorState from "../components/LoadErrorState.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import { addProject, detectProject, errorMessage } from "../api";
import { useEaseStore } from "../stores/ease";
import type { Discovery, Project } from "../types";
import { formatDateTime } from "../utils/datetime";

const store = useEaseStore();
const router = useRouter();
const toast = useAppToast();
const breakpoint = useBreakpoint();
// Below the `sm` threshold a five-column table is unusable; render cards instead.
const narrow = computed(() => breakpoint.smDown);

const dialog = ref(false);
const path = ref("");
const submitting = ref(false);
const detecting = ref(false);
const discovery = ref<Discovery | null>(null);
const loadError = ref("");

const stats = computed(() => {
  const targets = store.projects.reduce((sum, project) => sum + project.targets.length, 0);
  const managed = store.projects.reduce(
    (sum, project) => sum + project.targets.filter((target) => target.lifecycle === "managed").length,
    0,
  );
  return [
    { label: "已接入项目", value: store.projects.length },
    { label: "接入目标", value: targets },
    { label: "托管启动", value: managed },
  ];
});

const columns = [
  { key: "project", label: "项目" },
  { key: "root", label: "根目录" },
  { key: "targets", label: "接入目标" },
  { key: "created_at", label: "接入时间", width: 180 },
  { key: "actions", label: "操作", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
];

const detectedTargets = computed(() => {
  const targets = (discovery.value?.manifest?.targets ?? {}) as Record<string, { type?: string }>;
  return Object.entries(targets).map(([name, config]) => {
    const type = String(config?.type ?? "unknown");
    return { name, type, lifecycle: ["process_http", "process"].includes(type) ? "托管启动" : "外部服务" };
  });
});

const discoveryTitle = computed(() => {
  const manifest = discovery.value?.manifest ?? {};
  return String(manifest.name ?? manifest.id ?? "");
});

const canRegister = computed(() => {
  if (!discovery.value) return true;
  return discovery.value.writable || Boolean(discovery.value.existing_manifest);
});

watch(path, () => {
  discovery.value = null;
});

onMounted(async () => {
  try {
    await store.loadProjects();
    loadError.value = "";
  } catch (error) {
    loadError.value = errorMessage(error);
    toast.error(loadError.value);
  }
});

async function refresh() {
  try {
    await store.loadProjects(true);
    loadError.value = "";
  } catch (error) {
    loadError.value = errorMessage(error);
    toast.error(loadError.value);
  }
}

function openDialog() {
  dialog.value = true;
}

async function detect() {
  const value = path.value.trim();
  if (!value) {
    toast.warning("请填写项目根目录或 project.yaml 的路径");
    return;
  }
  detecting.value = true;
  try {
    discovery.value = await detectProject(value);
    if (!discovery.value.writable && !discovery.value.existing_manifest) {
      toast.warning("未能识别启动命令，请检查目录或在下方查看提示");
    }
  } catch (error) {
    discovery.value = null;
    toast.error(errorMessage(error));
  } finally {
    detecting.value = false;
  }
}

async function submit() {
  const value = path.value.trim();
  if (!value) {
    toast.warning("请填写项目根目录或 project.yaml 的路径");
    return;
  }
  submitting.value = true;
  try {
    const project = await addProject(value);
    store.upsertProject(project);
    store.rememberProject(project.id);
    dialog.value = false;
    path.value = "";
    discovery.value = null;
    toast.success("项目已接入");
    router.push(`/projects/${project.id}`);
  } catch (error) {
    toast.error(errorMessage(error));
  } finally {
    submitting.value = false;
  }
}

function enter(project: Project) {
  store.rememberProject(project.id);
  router.push(`/projects/${project.id}`);
}

function onRowClick(payload: { item: Project }) {
  enter(payload.item);
}

</script>

<template>
  <AppPageHeader
    title="已接入项目"
    subtitle="连接本地 agent 项目：读取 project.yaml 中的 target 与 surfaces，不复制、不修改源码。"
  >
    <template #actions>
      <VaButton preset="secondary" class="ease-btn-outline" :loading="store.loading" @click="refresh">
        <AppIcon name="refresh" :size="16" />
        刷新
      </VaButton>
      <VaButton class="ease-btn-primary" @click="openDialog">
        <AppIcon name="plus" :size="16" />
        接入新项目
      </VaButton>
    </template>
  </AppPageHeader>

  <div class="stat-grid">
    <div v-for="stat in stats" :key="stat.label" class="stat">
      <div class="label">{{ stat.label }}</div>
      <div class="value">{{ stat.value }}</div>
    </div>
  </div>

  <div class="panel">
    <div v-if="narrow && store.projects.length" class="project-cards">
      <button
        v-for="project in store.projects"
        :key="project.id"
        type="button"
        class="project-card"
        @click="enter(project)"
      >
        <span class="project-card__head">
          <span class="cell-strong">{{ project.name }}</span>
          <AppIcon name="chevron-right" :size="16" />
        </span>
        <span class="mono muted">{{ project.id }}</span>
        <span class="mono muted project-card__root">{{ project.root }}</span>
        <span class="chip-row">
          <StatusChip
            v-for="target in project.targets"
            :key="target.id"
            :label="`${target.name} · ${target.lifecycle === 'managed' ? '托管启动' : '外部服务'}`"
            :tone="target.lifecycle === 'managed' ? 'success' : 'info'"
          />
          <span v-if="!project.targets.length" class="muted">未声明</span>
        </span>
        <span class="mono muted project-card__time">{{ formatDateTime(project.created_at) }}</span>
      </button>
    </div>
    <div v-else class="table-wrap">
      <VaDataTable
        class="ease-table"
        :items="store.projects"
        :columns="columns"
        :loading="store.loading"
        hoverable
        clickable
        @row:click="onRowClick"
      >
        <template #cell(project)="{ rowData }">
          <div class="cell-strong">{{ rowData.name }}</div>
          <div class="mono muted">{{ rowData.id }}</div>
        </template>
        <template #cell(root)="{ rowData }">
          <span class="mono">{{ rowData.root }}</span>
        </template>
        <template #cell(targets)="{ rowData }">
          <div class="chip-row">
            <StatusChip
              v-for="target in rowData.targets"
              :key="target.id"
              :label="`${target.name} · ${target.lifecycle === 'managed' ? '托管启动' : '外部服务'}`"
              :tone="target.lifecycle === 'managed' ? 'success' : 'info'"
            />
            <span v-if="!rowData.targets.length" class="muted">未声明</span>
          </div>
        </template>
        <template #cell(created_at)="{ rowData }">
          <span class="mono muted">{{ formatDateTime(rowData.created_at) }}</span>
        </template>
        <template #cell(actions)="{ rowData }">
          <button
            type="button"
            class="ease-icon-btn"
            title="进入项目"
            aria-label="进入项目"
            @click.stop="enter(rowData)"
          >
            <AppIcon name="chevron-right" :size="16" />
          </button>
        </template>
        <template #no-data>
          <LoadErrorState
            v-if="loadError"
            :message="loadError"
            title="项目列表加载失败"
            :loading="store.loading"
            @retry="refresh"
          />
          <AppEmptyState
            v-else
            icon="projects"
            title="还没有接入项目"
            description="把本地 agent 项目的根目录路径告诉我，我会自动识别启动方式并生成 manifest。"
          >
            <template #actions>
              <VaButton class="ease-btn-primary" @click="openDialog">接入第一个项目</VaButton>
            </template>
          </AppEmptyState>
        </template>
      </VaDataTable>
    </div>
  </div>

  <VaModal v-model="dialog" title="接入新项目" max-width="480px" close-button hide-default-actions>
    <div class="register-body">
      <label class="field">
        <span class="field__label">项目根目录</span>
        <div class="path-row">
          <VaInput
            v-model="path"
            placeholder="/mnt/d/frontend/my-agent 或 D:\frontend\my-agent"
            clearable
            @keyup.enter="detect"
          />
          <VaButton preset="secondary" class="ease-btn-outline" :loading="detecting" @click="detect">检测</VaButton>
        </div>
      </label>

      <p class="page-sub">
        给一个目录会自动识别 package.json / pyproject / requirements 并生成 manifest（写入 EASE 目录，不动你的源码）；
        也可以直接给 project.yaml / project.json 的路径。Windows 路径会自动转换到 WSL（D:\... → /mnt/d/...）。
      </p>

      <div v-if="discovery" class="detect-panel">
        <div class="detect-head">
          <span class="mono">{{ discoveryTitle }}</span>
          <StatusChip v-if="discovery.existing_manifest" label="已有 manifest" tone="info" />
          <StatusChip v-else-if="discovery.writable" label="可自动识别" tone="success" />
          <StatusChip v-else label="无法自动识别" tone="warning" />
        </div>
        <div class="mono muted detect-root">{{ discovery.root }}</div>

        <div v-if="detectedTargets.length" class="chip-row">
          <StatusChip
            v-for="target in detectedTargets"
            :key="target.name"
            :label="`${target.name} · ${target.type} · ${target.lifecycle}`"
            tone="info"
          />
        </div>

        <VaAlert
          v-for="warning in discovery.warnings"
          :key="warning"
          :title="warning"
          color="warning"
          border="left"
          class="detect-alert"
        />
        <div v-if="discovery.notes.length" class="detect-notes">
          <div v-for="note in discovery.notes" :key="note">· {{ note }}</div>
        </div>
        <pre class="detect-yaml mono">{{ discovery.yaml }}</pre>
      </div>
    </div>

    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="dialog = false">取消</VaButton>
        <VaButton preset="secondary" class="ease-btn-outline" :loading="detecting" @click="detect">检测并预览</VaButton>
        <VaButton
          class="ease-btn-primary"
          :loading="submitting"
          :disabled="!canRegister"
          @click="submit"
        >
          确认接入
        </VaButton>
      </div>
    </template>
  </VaModal>
</template>

<style scoped>
.cell-strong {
  font-weight: 500;
}

.project-cards {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 4px;
}

.project-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
  padding: 14px 16px;
  text-align: left;
  color: inherit;
  font: inherit;
  background: transparent;
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-md);
  cursor: pointer;
  transition: background-color 0.18s ease, border-color 0.18s ease;
}

.project-card:hover {
  background: var(--ease-table-row-hover);
  border-color: var(--ease-line-strong);
}

.project-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.project-card__root {
  word-break: break-all;
}

.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.field {
  display: block;
  margin-bottom: 12px;
}

.path-row {
  display: flex;
  gap: 8px;
}

.path-row > *:first-child {
  flex: 1;
}

.detect-panel {
  margin-top: 8px;
  padding: 16px;
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-md);
  background: var(--ease-surface-alt);
}

.detect-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  font-weight: 500;
}

.detect-root {
  font-size: 12px;
  margin-bottom: 8px;
  word-break: break-all;
}

.detect-alert {
  margin-bottom: 8px;
}

.detect-notes {
  margin-bottom: 8px;
  color: var(--ease-muted);
  font-size: 14px;
  line-height: 1.7;
}

.detect-yaml {
  max-height: 220px;
  overflow: auto;
  margin: 0;
  padding: 12px;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  background: var(--ease-surface);
  border: 1px solid var(--ease-line);
  border-radius: var(--ease-radius-sm);
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

@media (max-width: 639px) {
  .path-row {
    flex-direction: column;
  }
}
</style>
