export interface Target {
  id: string;
  project_id: string;
  name: string;
  type: string;
  lifecycle: "external" | "managed" | string;
  config: Record<string, unknown>;
  status: string;
}

export interface TargetInput {
  name: string;
  type: string;
  config: Record<string, unknown>;
}

export interface TargetHealth {
  target_id: string;
  status: string;
  healthy: boolean;
  detail: string;
  url: string;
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

export interface Anchor {
  key?: string;
  file: string;
  rel_path: string;
  line_start: number;
  line_end: number;
  selector: string;
  slug?: string;
  title: string;
  level?: number | null;
  content_hash: string;
}

export interface SurfaceScanFile {
  key: string;
  path: string;
  sha256?: string;
  lines: number;
  anchors: Anchor[];
}

export interface SurfaceScanResult {
  project_id?: string;
  surfaces: Record<string, string[]>;
  files: SurfaceScanFile[];
  anchor_count: number;
  truncated?: boolean;
}

export interface RunBudget {
  max_tasks?: number | null;
  max_duration_s?: number | null;
  max_total_tokens?: number | null;
  max_cost_usd?: number | null;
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
  gate?: GateResult | Record<string, never>;
  error: string;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  taskset_name?: string;
  taskset_version_id?: string;
  taskset_version?: number;
  taskset_hash?: string;
  gate_config?: { gate: GateConfig | null; error: string } | null;
  taskset_version_info?: TasksetVersionInfo | null;
  budget?: RunBudget;
  trials?: number;
}

export interface RunBudgetState {
  limits?: RunBudget;
  used?: Record<string, number>;
  exhausted?: boolean;
  exhausted_by?: string;
  skipped_tasks?: number;
}

export interface TasksetVersionInfo {
  id: string;
  version: number;
  content_hash: string;
  taskset_name: string;
  created_at: string;
  source: string;
}

export interface TasksetVersionSummary {
  id: string;
  taskset_name: string;
  version: number;
  content_hash: string;
  task_count: number;
  source: string;
  note?: string;
  created_at: string;
  run_count: number;
  last_run: TasksetLastRun | null;
  is_current: boolean;
}

export type TasksetFileState = "clean" | "modified" | "untracked" | "missing";

export interface TasksetVersionListing {
  taskset_name: string;
  file_path: string;
  file_exists: boolean;
  file_hash: string;
  file_state: TasksetFileState | string;
  version_count: number;
  latest_version_id: string;
  current_version_id: string;
  versions: TasksetVersionSummary[];
}

export interface TasksetVersionDetail extends TasksetVersionSummary {
  project_id: string;
  content: string;
  tasks: Record<string, unknown>[];
  errors: { line: number; error: string }[];
}

export interface TasksetVersionSide {
  id: string;
  version: number | null;
  content_hash: string;
  task_count: number;
  created_at: string | null;
  label: string;
}

export type TaskDiffStatus = "added" | "removed" | "changed" | "unchanged";

export interface TaskDiffEntry {
  id: string;
  status: TaskDiffStatus;
  changed_fields: string[];
  from: Record<string, unknown> | null;
  to: Record<string, unknown> | null;
  diff: string;
}

export interface TasksetVersionCompare {
  taskset_name: string;
  from: TasksetVersionSide;
  to: TasksetVersionSide;
  summary: {
    added: number;
    removed: number;
    changed: number;
    unchanged: number;
    from_total: number;
    to_total: number;
  };
  duplicate_ids: string[];
  tasks: TaskDiffEntry[];
}

export interface RunSummary {
  total?: number;
  passed?: number;
  failed?: number;
  skipped?: number;
  scored?: number;
  pass_rate?: number;
  avg_score?: number;
  p95_duration_ms?: number;
  estimated_cost_usd?: number;
  dimensions?: Record<string, number>;
  risk_vetoes?: number;
  budget?: RunBudgetState;
  flaky_tasks?: number;
  trial_pass_rate?: number;
  [key: string]: unknown;
}

export interface GateConfig {
  strict?: boolean | null;
  min_pass_rate?: number | null;
  min_score?: number | null;
  max_p95_ms?: number | null;
  max_cost_usd?: number | null;
  no_regression?: boolean;
  baseline?: string;
  tags?: string[];
  tag_mode?: "any" | "all";
  risk_veto?: boolean;
}

export interface TasksetGate {
  name: string;
  path: string;
  gate: GateConfig | null;
  defaults: GateConfig;
}

export interface GateResult {
  ok: boolean;
  pass_rate?: number;
  messages?: string[];
  regressions?: string[];
  thresholds?: Record<string, unknown>;
  tags?: string[];
  tag_mode?: string;
  baseline?: string;
}

export interface Veto {
  name: string;
  dimension: string;
  evidence?: string;
}

export type AttributionCategory =
  | "dataset"
  | "rubric"
  | "model"
  | "chain"
  | "target_capability"
  | "unknown";

export interface Attribution {
  category: AttributionCategory | "";
  confidence: number;
  rule: string;
  reasons: string[];
  signals: Record<string, unknown>;
}

export interface AttributionRun {
  version: number;
  summary: {
    total: number;
    failed: number;
    skipped: number;
    unknown: number;
    by_category: Record<AttributionCategory, number>;
  };
  tasks: Record<string, Attribution>;
}

export interface RunEvent {
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface TrialResult {
  passed: boolean;
  score: number;
  duration_ms: number;
  skipped?: boolean;
  metrics?: Record<string, unknown>;
}

export interface TaskResult {
  passed: boolean;
  score: number;
  skipped: boolean;
  skip_reason: string;
  checks: Record<string, boolean>;
  duration_ms: number;
  tags?: string[];
  model?: string;
  usage?: Record<string, number>;
  estimated_cost_usd?: number;
  metrics?: Record<string, unknown>;
  attribution?: Attribution;
  trials?: TrialResult[];
  pass_rate?: number;
  score_avg?: number;
  score_std?: number;
  flaky?: boolean;
  score_report: {
    score: number;
    passed: boolean;
    dimensions: Record<string, number>;
    checks: ScoreCheck[];
    rubric?: Record<string, unknown>;
    vetoes?: Veto[];
    warnings?: string[];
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
  gate?: GateResult;
  attribution?: AttributionRun;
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
  anchors?: Anchor[];
  anchor_count?: number;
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

export interface VerificationGroup {
  task_ids: string[];
  before_avg: number | null;
  after_avg: number | null;
  delta: number | null;
  regressions: string[];
}

export type VerificationVerdict = "verified" | "weak" | "rejected" | "unsupported" | "error";

export interface Verification {
  candidate_id?: string;
  status: string;
  ok: boolean;
  verdict?: VerificationVerdict | string;
  detail?: string;
  before_avg?: number;
  after_avg?: number;
  delta?: number;
  tasks?: VerificationTask[];
  groups?: {
    affected: VerificationGroup;
    regression: VerificationGroup;
    holdout: VerificationGroup;
  };
  holdout_missing?: boolean;
  no_regression?: boolean;
  improved?: boolean;
  kept?: boolean;
  settings?: Record<string, number>;
  overlay?: string;
}

export interface ExperienceItem {
  id: number;
  project_id: string;
  project_name?: string;
  fingerprint: string;
  category: string;
  title: string;
  lesson: string;
  evidence: unknown[];
  created_at: string;
  scope: string;
  kind: string;
  status: string;
  tags: string[];
  confidence: number;
  source_run_id: string | null;
  source_candidate_id: string | null;
  source_change_id: string | null;
  applicability: string;
  usage_count: number;
  success_count: number;
  updated_at: string;
  similarity?: number;
  score?: number;
}

export interface ExperienceInput {
  project_id: string;
  title: string;
  lesson: string;
  category?: string;
  kind?: string;
  status?: string;
  tags?: string[];
  confidence?: number;
  applicability?: string;
}

export interface ExperiencePatch {
  title?: string;
  lesson?: string;
  category?: string;
  kind?: string;
  status?: string;
  tags?: string[];
  confidence?: number;
  applicability?: string;
  scope?: string;
}

export type ExperienceVersionSource = "create" | "update" | "merge" | "restore";

export interface ExperienceVersionInfo {
  id: string;
  experience_id: number;
  version: number;
  content_hash: string;
  source: ExperienceVersionSource;
  source_label: string;
  created_at: string;
  is_current: boolean;
}

export interface ExperienceVersionDetail extends ExperienceVersionInfo {
  content: Record<string, unknown>;
}

export interface ExperienceCompareSide {
  version_id: string;
  version: number | null;
  content_hash: string;
  content: Record<string, unknown>;
  created_at: string | null;
  label: string;
  source: string;
  is_current: boolean;
}

export interface ExperienceVersionCompare {
  from: ExperienceCompareSide;
  to: ExperienceCompareSide;
  summary: { changed_fields: string[] };
  fields: { field: string; label: string; from: unknown; to: unknown }[];
  unified: string;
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
  guidance_style?: "abstract" | "literal" | string;
  overfit_risk?: "low" | "medium" | "high" | string;
  literal_matches?: number;
  used_experience?: { id: number; title: string; similarity?: number }[];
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
  verdict?: VerificationVerdict | string;
  degraded?: boolean;
  holdout_missing?: boolean;
  regressions?: string[];
  groups?: {
    affected: VerificationGroup;
    regression: VerificationGroup;
    holdout: VerificationGroup;
  };
  settings?: Record<string, number>;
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

export interface TasksetCoverageAgent {
  name: string;
  scenarios: string[];
  covered: boolean;
  count: number;
  source?: "override" | "frontmatter" | "guessed" | string;
  confidence?: "high" | "medium" | "low" | string;
}

export interface TasksetCoverageAxis {
  axis: string;
  label: string;
  covered: boolean;
  count: number;
}

export interface TasksetCoverage {
  agents: TasksetCoverageAgent[];
  axes: TasksetCoverageAxis[];
  missing: string[];
  source?: "override" | "frontmatter" | "guessed" | "none" | string;
  notes?: string;
}

export interface TasksetQualityWarning {
  code: string;
  task_id: string;
  severity: "warning" | "error";
  message: string;
}

export interface TasksetQuality {
  score: number;
  errors: number;
  warnings: TasksetQualityWarning[];
  dropped: string[];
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
  coverage?: TasksetCoverage | null;
  quality?: TasksetQuality | null;
}

export interface TasksetSaveResult {
  path: string;
  count: number;
  version_id?: string;
  version?: number;
  content_hash?: string;
  version_created?: boolean;
}

export interface TasksetLastRun {
  id: string;
  status: RunStatus;
  created_at: string;
  ended_at: string | null;
  summary: RunSummary;
  pass_rate: number | null;
}

export interface TasksetEntry {
  name: string;
  path: string;
  count: number;
  size_bytes: number;
  updated_at: string;
  run_count?: number;
  last_run?: TasksetLastRun | null;
  gate?: GateConfig | null;
}

export interface TasksetListing {
  directory: string;
  tasksets: TasksetEntry[];
}

export interface TasksetRenameResult {
  name: string;
  old_name: string;
  path: string;
  versions?: { moved: number; merged: number; renumbered: number };
}

export interface TasksetDeleteResult {
  deleted: string;
  path: string;
  versions_kept?: number;
}
