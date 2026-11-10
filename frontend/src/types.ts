export interface Target {
  id: string;
  project_id: string;
  name: string;
  type: string;
  lifecycle: "external" | "managed" | string;
  config: Record<string, unknown>;
  status: string;
}

export interface Project {
  id: string;
  name: string;
  root: string;
  manifest_path: string;
  manifest: {
    id: string;
    name: string;
    root: string;
    manifest_path: string;
    targets: Record<string, { type: string }>;
    surfaces: Record<string, string[]>;
    safety: Record<string, unknown>;
  };
  targets: Target[];
  created_at: string;
}

export interface Discovery {
  root: string;
  manifest: Record<string, unknown>;
  yaml: string;
  notes: string[];
  warnings: string[];
  existing_manifest: string;
  writable: boolean;
}

export interface SurfaceFile {
  key: string;
  path: string;
  bytes: number;
  lines: number;
  sha256?: string;
  newline?: string;
  bom?: boolean;
}

export interface SurfaceListing {
  surfaces: Record<string, string[]>;
  files: SurfaceFile[];
}

export type RunStatus = "queued" | "preparing" | "running" | "finished" | "error" | "cancelled";

export interface Run {
  id: string;
  project_id: string;
  target_id: string;
  taskset_path: string;
  status: RunStatus;
  report_path: string;
  summary: RunSummary;
  error: string;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
}

export interface RunSummary {
  total?: number;
  passed?: number;
  failed?: number;
  skipped?: number;
  avg_score?: number;
  p95_duration_ms?: number;
  estimated_cost_usd?: number;
  [key: string]: unknown;
}

export interface RunEvent {
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface TaskResult {
  passed: boolean;
  score: number;
  skipped: boolean;
  skip_reason: string;
  checks: Record<string, boolean>;
  duration_ms: number;
  score_report: {
    score: number;
    passed: boolean;
    dimensions: Record<string, number>;
    checks: ScoreCheck[];
  };
}

export interface ScoreCheck {
  name: string;
  passed: boolean;
  dimension: string;
  weight?: number;
  expected?: unknown;
  actual?: unknown;
  evidence?: string;
  skipped?: boolean;
  skip_reason?: string;
}

export interface Report {
  version: number;
  name: string;
  target: {
    kind: string;
    lifecycle: string;
    protocol: string;
    version: string;
    caps: string[];
  };
  summary: RunSummary;
  tasks: Record<string, TaskResult>;
}

export interface EvidenceRow {
  task: string;
  check: string;
  expected?: string;
  observed?: string;
}

export interface DiffHunk {
  old_start: number;
  old_count: number;
  new_start: number;
  new_count: number;
  added: number;
  removed: number;
}

export interface SuggestionFile {
  path: string;
  anchor?: string;
  diff: string;
  before_sha256?: string;
  after_sha256?: string;
  newline?: string;
  bom?: boolean;
  block_lines?: string[];
  hunks?: DiffHunk[];
  added_lines?: number;
  removed_lines?: number;
}

export interface VerificationTask {
  task_id: string;
  before_score: number;
  after_score: number;
  before_passed: boolean;
  after_passed: boolean;
  skipped: boolean;
}

export interface Verification {
  candidate_id?: string;
  status: string;
  ok: boolean;
  detail?: string;
  before_avg?: number;
  after_avg?: number;
  delta?: number;
  tasks?: VerificationTask[];
  overlay?: string;
}

export interface ExperienceItem {
  id: number;
  project_id: string;
  fingerprint: string;
  category: string;
  title: string;
  lesson: string;
  evidence: unknown[];
  created_at: string;
  similarity?: number;
}

export type CandidateStatus =
  | "proposed"
  | "accepted"
  | "dismissed"
  | "verified"
  | "rejected"
  | "exported"
  | "applying"
  | "applied";

export interface Suggestion {
  id: string;
  title: string;
  category: string;
  rationale: string;
  confidence: number;
  risk: "low" | "medium" | "high" | string;
  evidence: EvidenceRow[];
  guidance: string;
  files: SuggestionFile[];
  writes_back: boolean;
  apply_supported?: boolean;
  project_id?: string;
  run_id?: string;
  status?: CandidateStatus | string;
  verification?: Verification;
  related_experience?: ExperienceItem[];
}

export interface ChangeFile {
  path: string;
  anchor?: string;
  before_sha256: string;
  after_sha256: string;
  newline?: string;
  bom?: boolean;
  hunks: DiffHunk[];
  added_lines: number;
  removed_lines: number;
  diff?: string;
}

export type ChangeStatus = "applying" | "applied" | "rolled_back" | "conflict" | "failed";
export type ChangeEvalStatus =
  | "pending"
  | "pending_reload"
  | "running"
  | "completed"
  | "error"
  | "unsupported"
  | "cancelled";

export interface ChangeEval {
  status: ChangeEvalStatus | string;
  mode?: string;
  target_name?: string;
  before_avg?: number;
  after_avg?: number;
  delta?: number;
  ok?: boolean;
  regressions?: string[];
  tasks?: VerificationTask[];
  detail?: string;
  started_at?: string;
  finished_at?: string;
}

export interface ChangeRecord {
  id: string;
  project_id: string;
  run_id: string;
  candidate_id: string;
  candidate_title: string;
  target_name: string;
  target_lifecycle: string;
  status: ChangeStatus | string;
  files: ChangeFile[];
  snapshot_dir?: string;
  eval: ChangeEval;
  warning: string;
  error: string;
  created_at: string;
  updated_at?: string;
  applied_at: string | null;
  rolled_back_at: string | null;
}

export interface ApplyResult {
  change: ChangeRecord;
  candidate: Suggestion;
  warning: string;
  eval: { status: string };
}

export interface RollbackResult {
  change: ChangeRecord;
  candidate: Suggestion | null;
}

export interface EvaluateResult {
  change: ChangeRecord;
  eval: { status: string };
}

export interface ExportResult {
  candidate_id: string;
  diff_path: string;
  preview_path: string;
  has_diff: boolean;
  outbox: string;
  writes_back: boolean;
}

export interface AblationRow {
  candidate_id: string;
  title: string;
  category: string;
  related_experience: number;
  without_experience: { status: string; ok: boolean; before_avg?: number; after_avg?: number; delta?: number };
  with_experience: { status: string; ok: boolean; before_avg?: number; after_avg?: number; delta?: number };
}

export interface Ablation {
  run_id: string;
  project_id: string;
  candidates: AblationRow[];
  summary: {
    with_experience: { candidates: number; verified: number; rate: number };
    without_experience: { candidates: number; verified: number; rate: number };
    verified_rate_delta: number;
  };
}

export interface TasksetPreview {
  path: string;
  count: number;
  tasks: Record<string, unknown>[];
  errors: { line: number; error: string }[];
}

export interface TasksetDraft {
  tasks: Record<string, unknown>[];
  jsonl: string;
  count: number;
  warnings: string[];
  mode: "rules" | "auto" | "llm";
  llm_used: boolean;
  project_id: string;
  suggested_path: string;
}

export interface TasksetSaveResult {
  path: string;
  count: number;
}

export interface TasksetEntry {
  name: string;
  path: string;
  count: number;
  size_bytes: number;
  updated_at: string;
}

export interface TasksetListing {
  directory: string;
  tasksets: TasksetEntry[];
}

export interface TasksetRenameResult {
  name: string;
  old_name: string;
  path: string;
}

export interface TasksetDeleteResult {
  deleted: string;
  path: string;
}
