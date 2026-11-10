<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { useRouter } from "vue-router";

import AppEmptyState from "../components/AppEmptyState.vue";
import AppIcon from "../components/AppIcon.vue";
import AppPageHeader from "../components/AppPageHeader.vue";
import StatusChip from "../components/StatusChip.vue";
import { useAppToast } from "../composables/useAppToast";
import {
  createRun,
  errorMessage,
  getProject,
  getSurfaceContent,
  listSurfaces,
  listTasksets,
} from "../api";
import { useEaseStore } from "../stores/ease";
import type { Project, SurfaceFile, SurfaceListing, TasksetEntry } from "../types";

const props = defineProps<{ id: string }>();
const store = useEaseStore();
const router = useRouter();
const toast = useAppToast();

const project = ref<Project | null>(null);
const surfaces = ref<SurfaceListing | null>(null);
const loading = ref(false);
const surfaceError = ref("");
const tasksetError = ref("");
const tasksets = ref<TasksetEntry[]>([]);
const tasksetDirectory = ref("");
const starting = ref(false);
const previewOpen = ref(false);
const preview = reactive({ path: "", text: "", loading: false });

const form = reactive({ target: "", taskset: "" });

const tasksetOptions = computed(() =>
  tasksets.value.map((item) => ({ ...item, label: `${item.name} · ${item.count} 条` })),
);

const targetColumns = [
  { key: "name", label: "名称", width: 150 },
  { key: "type", label: "类型", width: 160 },
  { key: "lifecycle", label: "接入方式", width: 150 },
  { key: "config", label: "连接配置" },
];

const surfaceColumns = [
  { key: "key", label: "分组", width: 130 },
  { key: "path", label: "文件" },
  { key: "lines", label: "行数", width: 90, thAlign: "right" as const, tdAlign: "right" as const },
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
  surfaceError.value = "";
  tasksetError.value = "";
  tasksets.value = [];
  tasksetDirectory.value = "";
  form.taskset = "";
  try {
    project.value = await getProject(props.id);
    store.rememberProject(props.id);
    if (!form.target) form.target = project.value.targets[0]?.name ?? "";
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
    toast.error(errorMessage(error));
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
  starting.value = true;
  try {
    const run = await createRun({
      project_id: project.value.id,
      target: form.target,
      taskset: form.taskset,
    });
    store.rememberProjectTaskset(project.value.id, form.taskset);
    router.push(`/runs/${run.id}`);
  } catch (error) {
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
      <VaButton preset="secondary" class="ease-btn-outline" @click="router.push(`/projects/${props.id}/experience`)">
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
        <h2 class="panel-title">接入目标（两种接入方式）</h2>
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
            <template #cell(config)="{ rowData }">
              <span class="mono muted">
                {{ rowData.config.base_url || rowData.config.command || "—" }}
              </span>
            </template>
          </VaDataTable>
        </div>
        <p class="page-sub hint">
          托管启动由 EASE 负责拉起进程并在评测结束后回收；外部服务由你自行启动，EASE 只做 HTTP 调用，不会重启或探测它是否在线。
        </p>
      </div>

      <div class="panel">
        <h2 class="panel-title">可读 Surface（写回仅限此处声明）</h2>
        <VaAlert v-if="surfaceError" :title="surfaceError" color="warning" border="left" class="block-gap" />
        <div v-if="surfaces && surfaces.files.length" class="table-wrap">
          <VaDataTable class="ease-table" :items="surfaces.files" :columns="surfaceColumns" hoverable>
            <template #cell(key)="{ rowData }">
              <span class="cell-strong">{{ rowData.key }}</span>
            </template>
            <template #cell(path)="{ rowData }">
              <span class="mono">{{ rowData.path }}</span>
            </template>
            <template #cell(lines)="{ rowData }">{{ rowData.lines }}</template>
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
  </VaInnerLoading>

  <VaModal v-model="previewOpen" :title="preview.path" size="large" close-button hide-default-actions>
    <div v-if="preview.loading" class="muted">加载中…</div>
    <pre v-else class="diff-block surface-preview">{{ preview.text }}</pre>
    <template #footer>
      <div class="modal-footer">
        <VaButton preset="secondary" class="ease-btn-outline" @click="previewOpen = false">关闭</VaButton>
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

@media (max-width: 767px) {
  .detail-grid,
  .run-form {
    grid-template-columns: 1fr;
  }
}
</style>
