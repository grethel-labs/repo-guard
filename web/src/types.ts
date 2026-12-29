export type ChangeState =
  | "working"
  | "waiting"
  | "ready"
  | "needs_human"
  | "merged"
  | "closed"
  | "revert_proposed";

export interface Session {
  user: string | null;
  setup_needed: boolean;
  setup_code_needed: boolean;
  version: string;
}

export interface EventEntry {
  id: number;
  at: string;
  kind: string;
  text: string;
  repository_id: number;
  change_id: number | null;
}

export interface Upgrade {
  name: string;
  current: string;
  new: string;
  kind: string;
  package_file: string;
}

export interface Change {
  id: number;
  repository_id: number;
  repository: string;
  number: number;
  title: string;
  url: string;
  branch: string;
  state: ChangeState;
  reason: string;
  head_sha: string;
  kinds: string[];
  upgrades: Upgrade[];
  security: boolean;
  rounds: number;
  agent_commits: boolean;
  ci_state: string;
  post_merge: string;
  updated_at: string;
}

export interface Job {
  id: number;
  kind: string;
  role: string;
  state: string;
  attempts: number;
  model_calls: number;
  created_at: string;
  finished_at: string | null;
  error: string;
  log?: string;
}

export interface ReviewFinding {
  severity: string;
  text: string;
  path: string;
  line: number;
}

export interface Fact {
  status: string;
  at: string;
  detail: {
    reason?: string;
    log?: string;
    summary?: string;
    refused_hosts?: string[];
    findings?: ReviewFinding[];
  };
}

export interface ChangeDetail extends Change {
  facts: Record<string, Fact>;
  events: EventEntry[];
  jobs: Job[];
}

export interface Overview {
  repositories: number;
  findings: number;
  changes: Record<ChangeState, number>;
  attention: Change[];
  runners: { known: number; online: number };
  roles: string[];
  events: EventEntry[];
}

export interface Checks {
  image: string;
  install: string[];
  prepare: string[];
  registries: string[];
  test: string[];
  extra_hosts: string[];
}

export interface Policy {
  automerge: string[];
  review: "agents" | "none";
  reviewers: string[];
  max_rounds: number;
  own_tests: "required" | "off";
  write_tests: boolean;
  require_ci: "always" | "when-present" | "never";
  ci_files: "human" | "auto";
  required_checks: { name: string; app: string }[];
  merge_method: "merge" | "squash" | "rebase";
  minimum_release_age_days: number;
  scan_interval_hours: number;
  max_open_changes: number;
  scan_on_push: boolean;
  build_wrappers: boolean;
}

export interface Repository {
  id: number;
  full_name: string;
  connection_id: number;
  connection: string;
  kind: string;
  enabled: boolean;
  policy: Partial<Policy>;
  effective_policy: Policy;
  checks: Checks | null;
  default_branch: string;
  branches: string[];
  has_ci: boolean;
  last_scan_at: string | null;
  next_scan_at: string | null;
  last_error: string;
  findings: number;
  open_changes: number;
}

export interface Vulnerability {
  id: string;
  package: string;
  version: string;
  ecosystem: string;
  file: string;
  branch: string;
  summary: string;
  severity: string;
  fixed_versions: string[];
  url: string;
  first_seen_at: string;
}

export interface RepositoryDetail extends Repository {
  packages: number;
  vulnerabilities: Vulnerability[];
  changes: Change[];
  events: EventEntry[];
  jobs: Job[];
}

export interface Connection {
  id: number;
  name: string;
  kind: string;
  base_url: string;
  auth: string;
  has_ca: boolean;
}

export interface Model {
  id: number;
  name: string;
  api: string;
  base_url: string;
  model: string;
  has_key: boolean;
}

export interface Runner {
  id: number;
  name: string;
  version: string;
  last_seen_at: string | null;
}

export interface ProvidedModel {
  available: boolean;
  url: string;
  model: string;
  models: string[];
  detail: string;
}

export interface Token {
  id: number;
  name: string;
  repositories: string[] | null;
}

export interface Settings {
  default_policy: Partial<Policy>;
  roles: Record<string, number>;
  provided_model: string;
  osv_url: string;
  osv_ca_pem: string;
  registry_hosts: string[];
  ci_wait_minutes: number;
  post_merge_watch_minutes: number;
  secrets: Record<string, boolean>;
}

export interface Meta {
  version: string;
  platforms: string[];
  default_base_urls: Record<string, string>;
  model_apis: string[];
  policy: Policy;
}
