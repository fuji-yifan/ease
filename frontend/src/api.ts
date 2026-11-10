import type {
  Ablation,
  ApplyResult,
  ChangeRecord,
  Discovery,
  EvaluateResult,
  ExperienceItem,
  ExportResult,
  Project,
  Report,
  RollbackResult,
  Run,
  RunEvent,
  Suggestion,
  SurfaceListing,
  TasksetDeleteResult,
  TasksetDraft,
  TasksetListing,
  TasksetPreview,
  TasksetRenameResult,
  TasksetSaveResult,
  Verification,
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

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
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
}

export function listProjects(): Promise<Project[]> {
  return request<Project[]>("/api/projects");
}

export function addProject(path: string): Promise<Project> {
  return request<Project>("/api/projects", { method: "POST", body: JSON.stringify({ path }) });
}

export function detectProject(path: string): Promise<Discovery> {
  return request<Discovery>("/api/projects/detect", { method: "POST", body: JSON.stringify({ path }) });
}

export function getProject(id: string): Promise<Project> {
  return request<Project>(`/api/projects/${encodeURIComponent(id)}`);
}

export function listSurfaces(id: string): Promise<SurfaceListing> {
  return request<SurfaceListing>(`/api/projects/${encodeURIComponent(id)}/surfaces`);
}

export function getSurfaceContent(id: string, path: string): Promise<{ path: string; text: string }> {
  const query = new URLSearchParams({ path });
  return request<{ path: string; text: string }>(`/api/projects/${encodeURIComponent(id)}/surfaces/content?${query}`);
}

export function previewTaskset(path: string): Promise<TasksetPreview> {
  const query = new URLSearchParams({ path });
  return request<TasksetPreview>(`/api/tasksets/preview?${query}`);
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
  return request<TasksetListing>(`/api/projects/${encodeURIComponent(projectId)}/tasksets`);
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

export function createRun(input: { project_id: string; target: string; taskset: string }): Promise<Run> {
  return request<Run>("/api/runs", { method: "POST", body: JSON.stringify(input) });
}

export function getRun(id: string): Promise<Run> {
  return request<Run>(`/api/runs/${encodeURIComponent(id)}`);
}

export function cancelRun(id: string): Promise<{ run_id: string; cancel_requested: boolean }> {
  return request(`/api/runs/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export function getReport(id: string): Promise<Report> {
  return request<Report>(`/api/runs/${encodeURIComponent(id)}/report`);
}

export function listEvents(id: string, after = 0): Promise<RunEvent[]> {
  return request<RunEvent[]>(`/api/runs/${encodeURIComponent(id)}/events?after=${after}`);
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
  return request<ChangeRecord[]>(`/api/projects/${encodeURIComponent(projectId)}/changes?${query}`);
}

export function getChange(id: string): Promise<ChangeRecord> {
  return request<ChangeRecord>(`/api/changes/${encodeURIComponent(id)}`);
}

export function reevaluateChange(id: string): Promise<EvaluateResult> {
  return request<EvaluateResult>(`/api/changes/${encodeURIComponent(id)}/evaluate`, {
    method: "POST",
  });
}

export function listExperience(id: string, q = "", limit = 50): Promise<ExperienceItem[]> {
  const query = new URLSearchParams();
  if (q) query.set("q", q);
  query.set("limit", String(limit));
  return request<ExperienceItem[]>(`/api/projects/${encodeURIComponent(id)}/experience?${query}`);
}

export function runAblation(id: string): Promise<Ablation> {
  return request<Ablation>(`/api/runs/${encodeURIComponent(id)}/ablation`, { method: "POST" });
}

const STREAM_EVENTS = [
  "run_started",
  "task_started",
  "task_done",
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
  if (error instanceof Error) return error.message;
  return String(error);
}
