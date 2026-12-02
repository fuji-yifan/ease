import type {
  Ablation,
  ApplyResult,
  AttributionRun,
  ChangeRecord,
  Discovery,
  EvaluateResult,
  ExperienceInput,
  ExperienceItem,
  ExperiencePatch,
  ExportResult,
  GateConfig,
  Project,
  Report,
  RollbackResult,
  Run,
  RunBudget,
  RunEvent,
  Suggestion,
  SurfaceListing,
  SurfaceScanResult,
  Target,
  TargetHealth,
  TargetInput,
  TasksetDeleteResult,
  TasksetDraft,
  TasksetGate,
  TasksetListing,
  TasksetPreview,
  TasksetRenameResult,
  TasksetSaveResult,
  TasksetVersionCompare,
  TasksetVersionDetail,
  TasksetVersionListing,
  Verification,
  ExperienceVersionCompare,
  ExperienceVersionDetail,
  ExperienceVersionInfo,
} from "./types";

const BASE = import.meta.env.VITE_API_BASE ?? "";

export class ApiRequestError extends Error {
  code: string;
  status: number;

  constructor(message: string, code: string, status: number) {
    super(message);
    this.name = "ApiRequestError";
    this.code = code;
    this.status = status;
  }
}

// Read-only requests get a deadline so a wedged backend cannot leave a page
// spinning forever. Mutating/evaluation endpoints stay unbounded on purpose:
// write-back, verification and ablation can legitimately run for minutes.
const READ_TIMEOUT_MS = 15000;

async function request<T>(path: string, init: RequestInit = {}, timeoutMs?: number): Promise<T> {
  let timer: number | undefined;
  let signal = init.signal;
  if (timeoutMs) {
    const controller = new AbortController();
    timer = window.setTimeout(() => controller.abort(), timeoutMs);
    signal = controller.signal;
  }
  try {
    const response = await fetch(`${BASE}${path}`, {
      ...init,
      signal,
      headers: {
        "Content-Type": "application/json",
        ...(init.headers ?? {}),
      },
    });
    const text = await response.text();
    let body: Record<string, unknown> = {};
    if (text) {
      try {
        body = JSON.parse(text) as Record<string, unknown>;
      } catch {
        throw new ApiRequestError(text.slice(0, 200), "INVALID_RESPONSE", response.status);
      }
    }
    if (!response.ok) {
      const error = (body.error ?? {}) as { code?: string; message?: string };
      throw new ApiRequestError(error.message ?? response.statusText, error.code ?? "HTTP_ERROR", response.status);
    }
    return body.data as T;
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new ApiRequestError("请求超时，请稍后重试", "TIMEOUT", 0);
    }
    throw error;
  } finally {
    if (timer !== undefined) window.clearTimeout(timer);
  }
}

function getJson<T>(path: string): Promise<T> {
  return request<T>(path, {}, READ_TIMEOUT_MS);
}

export function getHealth(): Promise<{ status: string }> {
  return getJson<{ status: string }>("/api/health");
}

export function listProjects(): Promise<Project[]> {
  return getJson<Project[]>("/api/projects");
}

export function addProject(path: string): Promise<Project> {
  return request<Project>("/api/projects", { method: "POST", body: JSON.stringify({ path }) });
}

export function detectProject(path: string): Promise<Discovery> {
  return request<Discovery>("/api/projects/detect", { method: "POST", body: JSON.stringify({ path }) });
}

export function getProject(id: string): Promise<Project> {
  return getJson<Project>(`/api/projects/${encodeURIComponent(id)}`);
}

export function listSurfaces(id: string): Promise<SurfaceListing> {
  return getJson<SurfaceListing>(`/api/projects/${encodeURIComponent(id)}/surfaces`);
}

export function getSurfaceContent(id: string, path: string): Promise<{ path: string; text: string }> {
  const query = new URLSearchParams({ path });
  return getJson<{ path: string; text: string }>(`/api/projects/${encodeURIComponent(id)}/surfaces/content?${query}`);
}

export function scanProjectSurfaces(
  id: string,
  input: { max_anchors?: number } = {},
): Promise<SurfaceScanResult> {
  return request<SurfaceScanResult>(`/api/projects/${encodeURIComponent(id)}/scan`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function previewTaskset(path: string): Promise<TasksetPreview> {
  const query = new URLSearchParams({ path });
  return getJson<TasksetPreview>(`/api/tasksets/preview?${query}`);
}

export function generateTaskset(
  projectId: string,
  input: { mode: "rules" | "auto" | "llm"; limit: number },
): Promise<TasksetDraft> {
  return request<TasksetDraft>(`/api/projects/${encodeURIComponent(projectId)}/tasksets/generate`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function saveTaskset(
  projectId: string,
  input: { name: string; content: string; overwrite?: boolean },
): Promise<TasksetSaveResult> {
  return request<TasksetSaveResult>(`/api/projects/${encodeURIComponent(projectId)}/tasksets/save`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function listTasksets(projectId: string): Promise<TasksetListing> {
  return getJson<TasksetListing>(`/api/projects/${encodeURIComponent(projectId)}/tasksets`);
}

export function renameTaskset(
  projectId: string,
  name: string,
  newName: string,
): Promise<TasksetRenameResult> {
  return request<TasksetRenameResult>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}`,
    { method: "PATCH", body: JSON.stringify({ new_name: newName }) },
  );
}

export function deleteTaskset(projectId: string, name: string): Promise<TasksetDeleteResult> {
  return request<TasksetDeleteResult>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}`,
    { method: "DELETE" },
  );
}

export function listTasksetVersions(projectId: string, name: string): Promise<TasksetVersionListing> {
  return getJson<TasksetVersionListing>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}/versions`,
  );
}

export function getTasksetVersion(
  projectId: string,
  name: string,
  versionId: string,
): Promise<TasksetVersionDetail> {
  return getJson<TasksetVersionDetail>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}/versions/${encodeURIComponent(versionId)}`,
  );
}

export function compareTasksetVersions(
  projectId: string,
  name: string,
  input: { from: string; to: string },
): Promise<TasksetVersionCompare> {
  const query = new URLSearchParams({ from: input.from, to: input.to });
  return getJson<TasksetVersionCompare>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}/versions/compare?${query}`,
  );
}

export function getTasksetGate(projectId: string, name: string): Promise<TasksetGate> {
  return getJson<TasksetGate>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}/gate`,
  );
}

export function putTasksetGate(projectId: string, name: string, gate: GateConfig): Promise<TasksetGate> {
  return request<TasksetGate>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}/gate`,
    { method: "PUT", body: JSON.stringify(gate) },
  );
}

export function deleteTasksetGate(projectId: string, name: string): Promise<{ name: string; deleted: boolean }> {
  return request<{ name: string; deleted: boolean }>(
    `/api/projects/${encodeURIComponent(projectId)}/tasksets/${encodeURIComponent(name)}/gate`,
    { method: "DELETE" },
  );
}

export function createTarget(projectId: string, input: TargetInput): Promise<Target> {
  return request<Target>(`/api/projects/${encodeURIComponent(projectId)}/targets`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function updateTarget(id: string, input: Partial<TargetInput>): Promise<Target> {
  return request<Target>(`/api/targets/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(input),
  });
}

export function deleteTarget(id: string): Promise<{ id: string; name: string; deleted: boolean }> {
  return request<{ id: string; name: string; deleted: boolean }>(`/api/targets/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export function targetUp(id: string): Promise<Target & { health: { healthy: boolean; detail: string } }> {
  return request<Target & { health: { healthy: boolean; detail: string } }>(
    `/api/targets/${encodeURIComponent(id)}/up`,
    { method: "POST" },
  );
}

export function targetDown(id: string): Promise<Target> {
  return request<Target>(`/api/targets/${encodeURIComponent(id)}/down`, { method: "POST" });
}

export function targetHealth(id: string): Promise<TargetHealth> {
  return getJson<TargetHealth>(`/api/targets/${encodeURIComponent(id)}/health`);
}

export function listRuns(params: {
  project_id?: string;
  taskset?: string;
  limit?: number;
}): Promise<Run[]> {
  const query = new URLSearchParams();
  if (params.project_id) query.set("project_id", params.project_id);
  if (params.taskset) query.set("taskset", params.taskset);
  if (params.limit) query.set("limit", String(params.limit));
  return getJson<Run[]>(`/api/runs?${query}`);
}

export function createRun(input: {
  project_id: string;
  target: string;
  taskset?: string;
  taskset_version_id?: string;
  budget?: RunBudget;
  trials?: number;
}): Promise<Run> {
  return request<Run>("/api/runs", { method: "POST", body: JSON.stringify(input) });
}

export function getRun(id: string): Promise<Run> {
  return getJson<Run>(`/api/runs/${encodeURIComponent(id)}`);
}

export function cancelRun(id: string): Promise<{ run_id: string; cancel_requested: boolean }> {
  return request(`/api/runs/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export function getReport(id: string): Promise<Report> {
  return getJson<Report>(`/api/runs/${encodeURIComponent(id)}/report`);
}

export function getRunAttribution(id: string): Promise<AttributionRun> {
  return getJson<AttributionRun>(`/api/runs/${encodeURIComponent(id)}/attribution`);
}

export function listEvents(id: string, after = 0): Promise<RunEvent[]> {
  return getJson<RunEvent[]>(`/api/runs/${encodeURIComponent(id)}/events?after=${after}`);
}

export function getSuggestions(id: string, refresh = false): Promise<Suggestion[]> {
  return request<Suggestion[]>(`/api/runs/${encodeURIComponent(id)}/suggestions${refresh ? "?refresh=true" : ""}`);
}

export function patchCandidate(id: string, status: string): Promise<Suggestion> {
  return request<Suggestion>(`/api/candidates/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify({ status }),
  });
}

export function verifyCandidate(id: string): Promise<{ candidate: Suggestion; verification: Verification }> {
  return request<{ candidate: Suggestion; verification: Verification }>(`/api/candidates/${encodeURIComponent(id)}/verify`, {
    method: "POST",
  });
}

export function exportCandidate(id: string): Promise<ExportResult> {
  return request<ExportResult>(`/api/candidates/${encodeURIComponent(id)}/export`, { method: "POST" });
}

export function applyCandidate(id: string, input: { confirm: boolean }): Promise<ApplyResult> {
  return request<ApplyResult>(`/api/candidates/${encodeURIComponent(id)}/apply`, {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export function rollbackChange(
  id: string,
  input: { confirm: boolean; force?: boolean },
): Promise<RollbackResult> {
  return request<RollbackResult>(`/api/changes/${encodeURIComponent(id)}/rollback`, {
    method: "POST",
    body: JSON.stringify({ confirm: input.confirm, force: input.force ?? false }),
  });
}

export function listChanges(projectId: string, status = "", limit = 100): Promise<ChangeRecord[]> {
  const query = new URLSearchParams({ limit: String(limit) });
  if (status) query.set("status", status);
  return getJson<ChangeRecord[]>(`/api/projects/${encodeURIComponent(projectId)}/changes?${query}`);
}

export function getChange(id: string): Promise<ChangeRecord> {
  return getJson<ChangeRecord>(`/api/changes/${encodeURIComponent(id)}`);
}

export function reevaluateChange(id: string): Promise<EvaluateResult> {
  return request<EvaluateResult>(`/api/changes/${encodeURIComponent(id)}/evaluate`, {
    method: "POST",
  });
}

export function listExperience(params: {
  project_id?: string;
  q?: string;
  status?: string;
  kind?: string;
  tag?: string;
  scope?: string;
  limit?: number;
}): Promise<ExperienceItem[]> {
  const query = new URLSearchParams();
  if (params.project_id) query.set("project_id", params.project_id);
  if (params.q) query.set("q", params.q);
  if (params.status) query.set("status", params.status);
  if (params.kind) query.set("kind", params.kind);
  if (params.tag) query.set("tag", params.tag);
  if (params.scope) query.set("scope", params.scope);
  query.set("limit", String(params.limit ?? 50));
  return getJson<ExperienceItem[]>(`/api/experience?${query}`);
}

export function createExperience(input: ExperienceInput): Promise<ExperienceItem> {
  return request<ExperienceItem>("/api/experience", { method: "POST", body: JSON.stringify(input) });
}

export function updateExperience(id: number, input: ExperiencePatch): Promise<ExperienceItem> {
  return request<ExperienceItem>(`/api/experience/${id}`, {
    method: "PATCH",
    body: JSON.stringify(input),
  });
}

export function deleteExperience(id: number): Promise<{ id: number; deleted: boolean }> {
  return request<{ id: number; deleted: boolean }>(`/api/experience/${id}`, { method: "DELETE" });
}

export function mergeExperience(id: number, targetId: number): Promise<ExperienceItem> {
  return request<ExperienceItem>(`/api/experience/${id}/merge`, {
    method: "POST",
    body: JSON.stringify({ target_id: targetId }),
  });
}

export function listExperienceVersions(id: number): Promise<{ version_count: number; versions: ExperienceVersionInfo[] }> {
  return getJson<{ version_count: number; versions: ExperienceVersionInfo[] }>(
    `/api/experience/${id}/versions`,
  );
}

export function getExperienceVersion(id: number, versionId: string): Promise<ExperienceVersionDetail> {
  return getJson<ExperienceVersionDetail>(`/api/experience/${id}/versions/${encodeURIComponent(versionId)}`);
}

export function compareExperienceVersions(
  id: number,
  from: string,
  to: string,
): Promise<ExperienceVersionCompare> {
  return getJson<ExperienceVersionCompare>(
    `/api/experience/${id}/versions/compare?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`,
  );
}

export function restoreExperience(id: number, versionId: string): Promise<ExperienceItem> {
  return request<ExperienceItem>(`/api/experience/${id}/restore`, {
    method: "POST",
    body: JSON.stringify({ version_id: versionId }),
  });
}

export function runAblation(id: string): Promise<Ablation> {
  return request<Ablation>(`/api/runs/${encodeURIComponent(id)}/ablation`, { method: "POST" });
}

const STREAM_EVENTS = [
  "run_started",
  "task_started",
  "task_done",
  "gate_ready",
  "suggestions_ready",
  "run_finished",
  "run_cancelled",
  "error",
];

export function streamEvents(
  runId: string,
  after: number,
  onEvent: (event: RunEvent) => void,
  onError?: (error: Event) => void,
): EventSource {
  const source = new EventSource(`${BASE}/api/runs/${encodeURIComponent(runId)}/events/stream?after=${after}`);
  for (const type of STREAM_EVENTS) {
    source.addEventListener(type, (raw) => {
      const message = raw as MessageEvent<string>;
      try {
        onEvent({
          seq: Number(message.lastEventId || 0),
          type,
          payload: JSON.parse(message.data || "{}") as Record<string, unknown>,
          created_at: new Date().toISOString(),
        });
      } catch {
        // Ignore malformed frames; polling still covers the run state.
      }
    });
  }
  if (onError) {
    source.onerror = onError;
  }
  return source;
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiRequestError) return `${error.message} (${error.code})`;
  // A bare TypeError here means the request never reached the API (backend down
  // or still starting up), so say that instead of the browser's "Failed to fetch".
  if (error instanceof TypeError) return "无法连接后端 API，请确认服务已启动后重试";
  if (error instanceof Error) return error.message;
  return String(error);
}
