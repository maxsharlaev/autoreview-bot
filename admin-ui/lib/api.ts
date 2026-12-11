const API_BASE = "/api/v1/admin";

export type AdminMe = {
  login: string;
  role: "admin" | "viewer";
  kind: string;
  session_ref?: string;
};

export type LoginResponse = {
  ok: boolean;
  role: string;
  kind: string;
};

export type SpaceId = number | `pat:${string}`;

export type SpaceItem = {
  id: SpaceId;
  login: string;
  type: "User" | "Organization" | "PAT";
  synced_at?: string;
};

export type SpaceListResponse = {
  items: SpaceItem[];
};

export type OpenFindings = {
  P0: number;
  P1: number;
  P2: number;
  P3: number;
};

export type RepoItem = {
  full_name: string;
  space_id: SpaceId;
  open_pr_count: number | null;
  has_open_prs: boolean | null;
  open_findings: OpenFindings;
  last_run_at: string | null;
};

export type RepoListResponse = {
  items: RepoItem[];
  limit: number;
  offset: number;
  has_next: boolean;
  total_count: number | null;
};

export type RepoPRItem = {
  number: number;
  title: string;
  head_sha_short: string;
  last_run_status: string | null;
};

export type RepoFindingItem = {
  id: string;
  owner_id?: string;
  stable_id: string;
  severity: string;
  title: string;
  path: string;
  line: number | null;
  pull_request_number: number;
};

export type AdminFindingItem = RepoFindingItem & {
  owner_id: string;
  repository: string;
  current_status: string;
  status_changed_by: string | null;
  status_changed_at: string | null;
  status_reason: string | null;
  updated_at: string;
};

export type AdminFindingDetail = AdminFindingItem & {
  scenario: string;
  evidence: string;
  recommendation: string;
};

export type AdminFindingList = {
  items: AdminFindingItem[];
  limit: number;
  offset: number;
  count: number;
  previous_cursor?: string | null;
  next_cursor?: string | null;
};

export type FindingSuppression = "accepted" | "false_positive";

export class AdminApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export type RepoDetailResponse = {
  full_name: string;
  space_id?: SpaceId;
  prs_available?: boolean;
  open_prs: RepoPRItem[];
  open_prs_count: number | null;
  open_prs_has_next: boolean;
  pr_limit: number;
  pr_offset: number;
  open_findings: RepoFindingItem[];
  open_findings_count: number;
  limit: number;
  offset: number;
};

async function parseError(res: Response): Promise<string> {
  try {
    const data = await res.json();
    if (typeof data?.detail === "string") return data.detail;
    return JSON.stringify(data?.detail ?? data);
  } catch {
    return res.statusText || `HTTP ${res.status}`;
  }
}

export async function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "GET",
    credentials: "include",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });
  if (!res.ok) throw new AdminApiError(await parseError(res), res.status);
  return res.json() as Promise<T>;
}

export async function apiPost<T>(path: string, body: unknown = {}, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    credentials: "include",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body ?? {}),
    cache: "no-store",
    signal,
  });
  if (!res.ok) throw new AdminApiError(await parseError(res), res.status);
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  return (text ? JSON.parse(text) : undefined) as T;
}

export function getMe(signal?: AbortSignal): Promise<AdminMe> {
  if (!signal) return apiGet<AdminMe>("/me");
  return withRequestDeadline((deadline) => apiGet<AdminMe>("/me", deadline), signal);
}

export function login(loginName: string, password: string): Promise<LoginResponse> {
  return apiPost<LoginResponse>("/login", { login: loginName, password });
}

export function logout(): Promise<void> {
  return apiPost<void>("/logout", {});
}

export function getSpaces(signal?: AbortSignal): Promise<SpaceListResponse> {
  return apiGet<SpaceListResponse>("/repository-spaces", signal);
}

type RepositoryRefresh = {
  id: string;
  status: "pending" | "complete" | "partial" | "failed";
};

export function refreshRepositorySpaces(spaceIds: string[]): Promise<RepositoryRefresh> {
  return apiPost<RepositoryRefresh>("/repository-spaces/refresh", { space_ids: spaceIds });
}

export function getRepositoryRefresh(id: string, signal?: AbortSignal): Promise<RepositoryRefresh> {
  return apiGet<RepositoryRefresh>(`/repository-spaces/refresh/${encodeURIComponent(id)}`, signal);
}

export function getRepositories(
  spaceIds: string[],
  hideEmptyPrs: boolean,
  limit: number,
  offset: number,
  signal?: AbortSignal
): Promise<RepoListResponse> {
  const params = new URLSearchParams({ hide_empty_prs: String(hideEmptyPrs), limit: String(limit), offset: String(offset) });
  spaceIds.forEach((id) => params.append("space", id));
  return apiGet<RepoListResponse>(`/repositories?${params}`, signal);
}

export function getFindings(query: string, signal?: AbortSignal): Promise<AdminFindingList> {
  return withRequestDeadline((deadline) => apiGet<AdminFindingList>(`/findings?${query}`, deadline), signal);
}

async function withRequestDeadline<T>(request: (signal: AbortSignal) => Promise<T>, signal?: AbortSignal): Promise<T> {
  const controller = new AbortController();
  const cancel = () => controller.abort(signal?.reason);
  if (signal?.aborted) cancel();
  else signal?.addEventListener("abort", cancel, { once: true });
  const timeout = new Error("Request timed out.");
  const timer = setTimeout(() => controller.abort(timeout), 15_000);
  try {
    return await request(controller.signal);
  } catch (error) {
    if (controller.signal.reason === timeout) throw timeout;
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}

export function getFinding(id: string, ownerId: string, signal?: AbortSignal): Promise<AdminFindingDetail> {
  const query = ownerId ? `?${new URLSearchParams({ owner_id: ownerId })}` : "";
  const path = `/findings/${encodeURIComponent(id)}${query}`;
  return withRequestDeadline((deadline) => apiGet<AdminFindingDetail>(path, deadline), signal);
}

export function reconcileFinding(id: string, expectedUpdatedAt: string, sessionRef: string): Promise<AdminFindingDetail> {
  return withRequestDeadline((signal) =>
    apiPost<AdminFindingDetail>(`/findings/${encodeURIComponent(id)}/reconcile`, {
      expected_updated_at: expectedUpdatedAt,
      expected_session_ref: sessionRef,
    }, signal)
  );
}

export function suppressFinding(
  id: string,
  status: FindingSuppression,
  reason: string,
  expectedUpdatedAt: string,
  sessionRef: string
): Promise<AdminFindingDetail> {
  return withRequestDeadline((signal) =>
    apiPost<AdminFindingDetail>(`/findings/${encodeURIComponent(id)}/suppress`, {
      status,
      reason,
      expected_updated_at: expectedUpdatedAt,
      expected_session_ref: sessionRef,
    }, signal)
  );
}

export function unsuppressFinding(id: string, expectedUpdatedAt: string, sessionRef: string): Promise<AdminFindingDetail> {
  return withRequestDeadline((signal) =>
    apiPost<AdminFindingDetail>(`/findings/${encodeURIComponent(id)}/unsuppress`, {
      expected_updated_at: expectedUpdatedAt,
      expected_session_ref: sessionRef,
    }, signal)
  );
}

export function getSpaceRepos(
  spaceId: SpaceId,
  hideEmptyPrs = true,
  limit = 50,
  offset = 0,
  signal?: AbortSignal
): Promise<RepoListResponse> {
  const params = new URLSearchParams();
  params.set("hide_empty_prs", String(hideEmptyPrs));
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  const path = typeof spaceId === "number" ? "/spaces" : "/repository-spaces";
  return apiGet<RepoListResponse>(`${path}/${encodeURIComponent(spaceId)}/repos?${params}`, signal);
}

export function getRepoDetail(
  owner: string,
  repo: string,
  spaceId?: SpaceId,
  limit = 50,
  offset = 0,
  findingId?: string | null,
  signal?: AbortSignal,
  prLimit = 50,
  prOffset = 0
): Promise<RepoDetailResponse> {
  const params = new URLSearchParams();
  if (typeof spaceId === "number") {
    params.set("installation_id", String(spaceId));
  } else if (spaceId !== undefined) {
    params.set("pat_owner_id", spaceId.slice("pat:".length));
  }
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  params.set("pr_limit", String(prLimit));
  params.set("pr_offset", String(prOffset));
  if (findingId) {
    params.set("finding_id", findingId);
  }
  return apiGet<RepoDetailResponse>(`/repos/${owner}/${repo}?${params}`, signal);
}
