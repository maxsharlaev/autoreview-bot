"use client";

import { useEffect, useState, useCallback, useRef, Suspense } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";
import {
  getMe,
  getSpaces,
  getRepositories,
  getRepositoryRefresh,
  getRepoDetail,
  refreshRepositorySpaces,
  type AdminMe,
  type SpaceId,
  type SpaceItem,
  type RepoItem,
  type RepoDetailResponse,
  type RepoPRItem,
  type RepoFindingItem,
} from "@/lib/api";
import { Shell } from "@/components/Shell";
import { SpacePicker } from "@/components/SpacePicker";

type LoadState = "idle" | "loading" | "loaded" | "error";
type FindingSearchState = "idle" | "searching" | "found" | "not_found" | "error";

const FINDINGS_LIMIT = 50;
const PRS_LIMIT = 50;
const REPOS_LIMIT = 50;

function detailRequestKey(
  spaceId: SpaceId | undefined,
  fullName: string,
  offset: number,
  prOffset: number
): string {
  return `${spaceId}:${fullName}:${offset}:${prOffset}`;
}

function openPrLabel(repo: RepoItem): string {
  if (repo.has_open_prs === true) return "Yes";
  if (repo.has_open_prs === false) return "No";
  return "—";
}

function SpacesNotice({
  state,
  error,
  count,
}: {
  state: LoadState;
  error: string | null;
  count: number;
}) {
  if (state === "loading") {
    return (
      <div className="card">
        <p className="muted">Loading spaces…</p>
      </div>
    );
  }
  if (state === "error") {
    return (
      <div className="card card-error">
        <h2>Error loading spaces</h2>
        <p className="error">{error}</p>
        <p className="muted">
          Try loading the catalog again.
        </p>
      </div>
    );
  }
  if (state === "loaded" && count === 0) {
    return (
      <div className="card">
        <h2>No spaces found</h2>
        <p className="muted">
          Spaces appear after the first successful sync.
        </p>
      </div>
    );
  }
  return null;
}

function isAbortError(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    "name" in err &&
    (err as { name?: unknown }).name === "AbortError"
  );
}

function RepositoriesContent() {
  const router = useRouter();
  const searchParams = useSearchParams();

  const [me, setMe] = useState<AdminMe | null>(null);
  const [spaces, setSpaces] = useState<SpaceItem[]>([]);
  const [spacesState, setSpacesState] = useState<LoadState>("idle");
  const [spacesError, setSpacesError] = useState<string | null>(null);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [loadedRefreshVersion, setLoadedRefreshVersion] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshId, setRefreshId] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<string | null>(null);

  const [repos, setRepos] = useState<RepoItem[]>([]);
  const [reposState, setReposState] = useState<LoadState>("idle");
  const [reposError, setReposError] = useState<string | null>(null);
  const [reposPage, setReposPage] = useState({ filter: "", offset: 0 });
  const [reposHasNext, setReposHasNext] = useState(false);
  const [reposTotal, setReposTotal] = useState<number | null>(null);
  const [hideEmptyPrs, setHideEmptyPrs] = useState(true);

  const selectedRepo = searchParams.get("repo");
  const highlightFindingId = searchParams.get("finding");
  const [repoDetail, setRepoDetail] = useState<RepoDetailResponse | null>(null);
  const [loadedDetailKey, setLoadedDetailKey] = useState<string | null>(null);
  const [detailState, setDetailState] = useState<LoadState>("idle");
  const [detailError, setDetailError] = useState<string | null>(null);
  const [findingsOffset, setFindingsOffset] = useState(0);
  const [prsOffset, setPrsOffset] = useState(0);
  const [findingSearchState, setFindingSearchState] = useState<FindingSearchState>("idle");
  const [findingSearchError, setFindingSearchError] = useState<string | null>(null);

  const reposRequestGen = useRef(0);
  const detailRequestGen = useRef(0);
  const findingSearchGen = useRef(0);
  const lookupResultRef = useRef<{
    key: string;
    status: "searching" | "found" | "not_found" | "error";
  } | null>(null);
  const repoDetailRef = useRef<RepoDetailResponse | null>(null);
  repoDetailRef.current = repoDetail;
  const loadedDetailKeyRef = useRef<string | null>(null);
  const detailRequestKeyRef = useRef<string | null>(null);
  const loadRepoDetailRef = useRef<
    (fullName: string, offset: number, prOffset: number, requestGen: number) => void
  >(() => {});

  useEffect(() => {
    let cancelled = false;
    getMe()
      .then((principal) => {
        if (!cancelled) setMe(principal);
      })
      .catch(() => {
        if (!cancelled) router.replace("/login/");
      });
    return () => {
      cancelled = true;
    };
  }, [router]);

  const spaceParam = searchParams.get("space");
  const requestedFilters = searchParams.getAll("filter_space");
  if (!selectedRepo && spaceParam && requestedFilters.length === 0) requestedFilters.push(spaceParam);
  const filterParams = spacesState === "loaded"
    ? requestedFilters.filter((id) => spaces.some((space) => String(space.id) === id))
    : requestedFilters;
  const filterKey = JSON.stringify(filterParams);
  const selectedSpace = spaceParam ? spaces.find((space) => String(space.id) === spaceParam) : undefined;
  const spaceId = selectedSpace?.id;
  const canLoadDetail = spacesState === "loaded" && (!spaceParam || Boolean(selectedSpace));
  const reposOffset = reposPage.filter === filterKey ? reposPage.offset : 0;
  const spaceMissing = spacesState === "loaded" && Boolean(spaceParam) && !selectedSpace;

  useEffect(() => {
    if (!me) return;
    let cancelled = false;
    setSpacesState("loading");
    setSpacesError(null);
    getSpaces()
      .then((res) => {
        if (cancelled) return;
        if (refreshVersion > 0) {
          detailRequestGen.current += 1;
          detailRequestKeyRef.current = null;
          loadedDetailKeyRef.current = null;
          repoDetailRef.current = null;
          findingSearchGen.current += 1;
          lookupResultRef.current = null;
          setFindingSearchState("idle");
          setFindingSearchError(null);
          setLoadedDetailKey(null);
          setRepoDetail(null);
          setLoadedRefreshVersion(refreshVersion);
        }
        setSpaces(res.items);
        setSpacesState("loaded");
      })
      .catch((err) => {
        if (cancelled) return;
        setSpacesError(err instanceof Error ? err.message : "Failed to load spaces");
        setSpacesState("error");
      });
    return () => {
      cancelled = true;
    };
  }, [me, refreshVersion]);

  useEffect(() => {
    if (selectedRepo || spacesState !== "loaded") return;
    const controller = new AbortController();
    reposRequestGen.current += 1;
    const currentGen = reposRequestGen.current;
    setReposState("loading");
    setReposError(null);
    getRepositories(JSON.parse(filterKey), hideEmptyPrs, REPOS_LIMIT, reposOffset, controller.signal)
      .then((res) => {
        if (currentGen !== reposRequestGen.current || controller.signal.aborted) return;
        setRepos(res.items);
        setReposHasNext(res.has_next);
        setReposTotal(res.total_count);
        setReposState("loaded");
      })
      .catch((err) => {
        if (controller.signal.aborted || isAbortError(err)) return;
        if (currentGen !== reposRequestGen.current) return;
        setReposError(err instanceof Error ? err.message : "Failed to load repositories");
        setReposState("error");
      });
    return () => {
      controller.abort();
      reposRequestGen.current += 1;
    };
  }, [filterKey, hideEmptyPrs, reposOffset, selectedRepo, spacesState, loadedRefreshVersion]);

  const loadRepoDetail = useCallback(
    (fullName: string, offset: number, prOffset: number, requestGen: number) => {
      if (!canLoadDetail) return;
      const key = `${spaceId}:${fullName}`;
      const resolvedSpace = loadedDetailKeyRef.current === key ? repoDetailRef.current?.space_id : undefined;
      detailRequestKeyRef.current = detailRequestKey(spaceId, fullName, offset, prOffset);
      setDetailState("loading");
      setDetailError(null);
      const [owner, repo] = fullName.split("/");
      getRepoDetail(
        owner,
        repo,
        spaceId ?? resolvedSpace,
        FINDINGS_LIMIT,
        offset,
        null,
        undefined,
        PRS_LIMIT,
        prOffset
      )
        .then((res) => {
          if (requestGen !== detailRequestGen.current) return;
          loadedDetailKeyRef.current = key;
          repoDetailRef.current = res;
          setLoadedDetailKey(key);
          setRepoDetail(res);
          setDetailState("loaded");
        })
        .catch((err) => {
          if (requestGen !== detailRequestGen.current) return;
          setDetailError(err instanceof Error ? err.message : "Failed to load repository details");
          setDetailState("error");
        });
    },
    [canLoadDetail, spaceId]
  );
  loadRepoDetailRef.current = loadRepoDetail;

  useEffect(() => {
    if (!me || !canLoadDetail || !selectedRepo) return;
    if (findingSearchState === "searching") return;
    if (highlightFindingId && findingSearchState === "idle") return;
    if (
      repoDetail &&
      loadedDetailKey === `${spaceId}:${selectedRepo}` &&
      repoDetail.full_name === selectedRepo &&
      repoDetail.offset === findingsOffset &&
      repoDetail.pr_offset === prsOffset
    ) {
      return;
    }
    const wantedKey = detailRequestKey(spaceId, selectedRepo, findingsOffset, prsOffset);
    if (detailRequestKeyRef.current === wantedKey) return;
    detailRequestKeyRef.current = wantedKey;
    detailRequestGen.current += 1;
    const currentGen = detailRequestGen.current;
    loadRepoDetail(selectedRepo, findingsOffset, prsOffset, currentGen);
  }, [
    me,
    canLoadDetail,
    spaceId,
    selectedRepo,
    findingsOffset,
    prsOffset,
    loadRepoDetail,
    findingSearchState,
    highlightFindingId,
    repoDetail,
    loadedDetailKey,
  ]);

  const userReady = me !== null;

  // Keyed by user / space / repo / finding. Own output (search state, loaded
  // detail) must not retrigger the request (AR-49-008).
  useEffect(() => {
    // A settled lookup is only valid while this deep link stays open. Leaving
    // it and coming back must search again if the finding is no longer on screen.
    if (!highlightFindingId) {
      lookupResultRef.current = null;
      return;
    }
    if (!userReady || !canLoadDetail || !selectedRepo) {
      return;
    }

    const lookupKey = `${spaceId}:${selectedRepo}:${highlightFindingId}`;
    const settled = lookupResultRef.current;
    if (settled && settled.key === lookupKey && settled.status !== "searching") {
      return;
    }

    const detail = repoDetailRef.current;
    if (
      detail &&
      loadedDetailKeyRef.current === `${spaceId}:${selectedRepo}` &&
      detail.open_findings.some((finding) => finding.id === highlightFindingId)
    ) {
      lookupResultRef.current = { key: lookupKey, status: "found" };
      setFindingSearchError(null);
      setFindingSearchState("found");
      return;
    }

    const controller = new AbortController();
    findingSearchGen.current += 1;
    const currentSearchGen = findingSearchGen.current;
    lookupResultRef.current = { key: lookupKey, status: "searching" };
    setFindingSearchError(null);
    setFindingSearchState("searching");

    const findingSpaceId = spaceId;
    const [owner, repo] = selectedRepo.split("/");
    const findingId = highlightFindingId;
    const repoName = selectedRepo;

    async function searchForFinding() {
      if (currentSearchGen !== findingSearchGen.current) return;

      try {
        const res = await getRepoDetail(
          owner,
          repo,
          findingSpaceId,
          FINDINGS_LIMIT,
          0,
          findingId,
          controller.signal
        );

        if (currentSearchGen !== findingSearchGen.current || controller.signal.aborted) return;

        const found = res.open_findings.some((finding) => finding.id === findingId);
        detailRequestGen.current += 1;
        detailRequestKeyRef.current = detailRequestKey(
          findingSpaceId,
          repoName,
          res.offset,
          res.pr_offset
        );
        const key = `${findingSpaceId}:${repoName}`;
        loadedDetailKeyRef.current = key;
        repoDetailRef.current = res;
        lookupResultRef.current = { key: lookupKey, status: found ? "found" : "not_found" };
        setLoadedDetailKey(key);
        setFindingsOffset(res.offset);
        setPrsOffset(res.pr_offset);
        setRepoDetail(res);
        setDetailState("loaded");
        setFindingSearchState(found ? "found" : "not_found");
      } catch (err) {
        if (controller.signal.aborted || isAbortError(err)) return;
        if (currentSearchGen !== findingSearchGen.current) return;
        lookupResultRef.current = { key: lookupKey, status: "error" };
        setFindingSearchError(err instanceof Error ? err.message : "Search failed");
        setFindingSearchState("error");
        setFindingsOffset(0);
        detailRequestGen.current += 1;
        const gen = detailRequestGen.current;
        loadRepoDetailRef.current(repoName, 0, 0, gen);
      }
    }

    searchForFinding();

    return () => {
      controller.abort();
      findingSearchGen.current += 1;
      if (
        lookupResultRef.current?.key === lookupKey &&
        lookupResultRef.current.status === "searching"
      ) {
        lookupResultRef.current = null;
      }
    };
  }, [userReady, canLoadDetail, spaceId, selectedRepo, highlightFindingId, loadedRefreshVersion]);

  useEffect(() => {
    if (findingSearchState === "found" && highlightFindingId && repoDetail) {
      const element = document.getElementById(`finding-${highlightFindingId}`);
      if (element) {
        element.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
  }, [findingSearchState, highlightFindingId, repoDetail]);

  useEffect(() => {
    if (!selectedRepo) {
      setRepoDetail(null);
      setDetailState("idle");
      setDetailError(null);
      setFindingsOffset(0);
      setPrsOffset(0);
      setFindingSearchState("idle");
      setFindingSearchError(null);
      lookupResultRef.current = null;
      loadedDetailKeyRef.current = null;
      setLoadedDetailKey(null);
      detailRequestKeyRef.current = null;
      repoDetailRef.current = null;
    }
  }, [selectedRepo]);

  function handleSpaceChange(ids: string[]) {
    const params = new URLSearchParams();
    ids.forEach((id) => params.append("filter_space", id));
    router.replace(`?${params.toString()}`);
  }

  function handleToggleHideEmpty() {
    setReposPage({ filter: filterKey, offset: 0 });
    setHideEmptyPrs((prev) => !prev);
  }

  function handlePrevReposPage() {
    setReposPage({ filter: filterKey, offset: Math.max(0, reposOffset - REPOS_LIMIT) });
  }

  function handleNextReposPage() {
    if (reposHasNext) setReposPage({ filter: filterKey, offset: reposOffset + REPOS_LIMIT });
  }

  function formatDate(dateStr: string | null): string {
    if (!dateStr) return "—";
    try {
      return new Date(dateStr).toLocaleString();
    } catch {
      return "—";
    }
  }

  function findingsTotal(f: RepoItem["open_findings"]): number {
    return f.P0 + f.P1 + f.P2 + f.P3;
  }

  function handleRepoClick(repo: RepoItem) {
    const params = new URLSearchParams();
    filterParams.forEach((id) => params.append("filter_space", id));
    params.set("space", String(repo.space_id));
    params.set("repo", repo.full_name);
    router.push(`?${params.toString()}`);
  }

  function handleBackToList() {
    const params = new URLSearchParams();
    filterParams.forEach((id) => params.append("filter_space", id));
    router.push(`?${params.toString()}`);
  }

  function runStatusClass(status: string | null): string {
    if (!status) return "";
    if (status === "completed") return "status-success";
    if (status === "error" || status === "failed") return "status-danger";
    if (status === "skipped") return "status-warn";
    return "";
  }

  function severityClass(sev: string): string {
    if (sev === "P0") return "sev-p0";
    if (sev === "P1") return "sev-p1";
    if (sev === "P2") return "sev-p2";
    if (sev === "P3") return "sev-p3";
    return "";
  }

  function handlePrevPage() {
    setFindingsOffset((prev) => Math.max(0, prev - FINDINGS_LIMIT));
  }

  function handleNextPage() {
    if (repoDetail && findingsOffset + FINDINGS_LIMIT < repoDetail.open_findings_count) {
      setFindingsOffset((prev) => prev + FINDINGS_LIMIT);
    }
  }

  function handlePrevPrPage() {
    setPrsOffset((prev) => Math.max(0, prev - PRS_LIMIT));
  }

  function handleNextPrPage() {
    if (repoDetail?.open_prs_has_next) {
      setPrsOffset((prev) => prev + PRS_LIMIT);
    }
  }

  useEffect(() => {
    if (!refreshId) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        if (!refreshId) return;
        const result = await getRepositoryRefresh(refreshId, controller.signal);
        if (controller.signal.aborted) return;
        if (result.status === "pending") {
          timer = setTimeout(poll, 1500);
          return;
        }
        setRefreshVersion((version) => version + 1);
        if (result.status === "partial") setRefreshError("Some repository data could not be refreshed.");
        if (result.status === "failed") setRefreshError("Repository refresh failed.");
      } catch (err) {
        if (controller.signal.aborted) return;
        setRefreshError(err instanceof Error ? err.message : "Failed to refresh repositories");
      }
      setRefreshId(null);
      setRefreshing(false);
    }
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [refreshId]);

  if (!me) {
    return (
      <div className="login-container">
        <p className="muted">Checking session…</p>
      </div>
    );
  }

  async function handleRefresh() {
    setRefreshing(true);
    setRefreshError(null);
    try {
      const detailSpaceId = spaceId ?? repoDetail?.space_id;
      const ids = selectedRepo && detailSpaceId !== undefined ? [String(detailSpaceId)] : filterParams;
      const result = await refreshRepositorySpaces(ids);
      setRefreshId(result.id);
    } catch (err) {
      setRefreshError(err instanceof Error ? err.message : "Failed to refresh repositories");
      setRefreshing(false);
    }
  }

  const refreshControl = me.role === "admin" && (
    <button type="button" className="secondary" disabled={refreshing} onClick={handleRefresh}>
      {refreshing ? "Refreshing…" : "Refresh"}
    </button>
  );
  const refreshNotice = refreshError && <p role="alert" className="error">{refreshError}</p>;
  const spaceLabels = new Map(spaces.map((space) => [space.id, space.login]));
  const visibleSpaces = spaces.filter((space) => !filterParams.length || filterParams.includes(String(space.id)));
  const lastSynced = visibleSpaces.map((space) => space.synced_at ?? "").sort()[0];

  if (selectedRepo) {
    const isSearchingFinding = findingSearchState === "searching";
    const findingNotFound = findingSearchState === "not_found" && highlightFindingId;
    const findingSearchFailed = findingSearchState === "error" && highlightFindingId;
    const detailIsCurrent = loadedDetailKey === `${spaceId}:${selectedRepo}`;
    const displaySpace = selectedSpace ?? (detailIsCurrent
      ? spaces.find((space) => space.id === repoDetail?.space_id)
      : undefined);

    return (
      <Shell user={me} pageTitle={selectedRepo}>
        <div className="breadcrumb">
          <button type="button" className="link-button" onClick={handleBackToList}>
            ← Back to Repositories
          </button>
        </div>

        <div className="toolbar repository-toolbar">
          <span className="muted">{displaySpace?.login}{displaySpace?.synced_at && ` · Catalog synced ${formatDate(displaySpace.synced_at)}`}</span>
          <div className="toolbar-right">{refreshControl}</div>
        </div>
        {refreshNotice}
        <SpacesNotice state={spacesState} error={spacesError} count={spaces.length} />

        {spaceMissing && <p role="alert" className="card card-error">The selected space is unavailable.</p>}

        {canLoadDetail && isSearchingFinding && (
          <div className="card">
            <p className="muted">Searching for finding…</p>
          </div>
        )}

        {canLoadDetail &&
          !isSearchingFinding &&
          detailState !== "error" &&
          !(detailState === "loaded" && detailIsCurrent && repoDetail) && (
          <div className="card">
            <p className="muted">Loading repository details…</p>
          </div>
        )}

        {canLoadDetail && detailState === "error" && (
          <div className="card card-error">
            <h2>Error loading repository</h2>
            <p className="error">{detailError}</p>
          </div>
        )}

        {canLoadDetail &&
          detailState === "loaded" &&
          detailIsCurrent &&
          repoDetail && (
          <>
            {findingSearchFailed && (
              <div className="card card-error">
                <p className="muted">
                  Failed to search for finding <code>{highlightFindingId}</code>:{" "}
                  <span className="error">{findingSearchError}</span>
                </p>
                <p className="muted">
                  The finding may still exist. Try reloading the page.
                </p>
              </div>
            )}

            {findingNotFound && (
              <div className="card card-warn">
                <p className="muted">
                  Finding <code>{highlightFindingId}</code> was not found in open findings. It may
                  have been resolved or suppressed.
                </p>
              </div>
            )}

            <section className="section">
              <h2 className="section-title">
                Open Pull Requests
                {repoDetail.open_prs_count !== null ? ` (${repoDetail.open_prs_count})` : ""}
              </h2>
              {repoDetail.prs_available === false ? (
                <div className="card"><p className="muted">Pull request data is unavailable for this space.</p></div>
              ) : repoDetail.open_prs.length === 0 && prsOffset === 0 ? (
                <div className="card">
                  <p className="muted">No open pull requests in this repository.</p>
                </div>
              ) : (
                <>
                  <div className="table-container">
                    <table className="table">
                      <thead>
                        <tr>
                          <th>#</th>
                          <th>Title</th>
                          <th>Head</th>
                          <th>Last Run</th>
                        </tr>
                      </thead>
                      <tbody>
                        {repoDetail.open_prs.map((pr: RepoPRItem) => (
                          <tr key={pr.number}>
                            <td className="mono">
                              <a
                                href={`https://github.com/${selectedRepo}/pull/${pr.number}`}
                                target="_blank"
                                rel="noopener noreferrer"
                              >
                                #{pr.number}
                              </a>
                            </td>
                            <td>{pr.title}</td>
                            <td className="mono muted">{pr.head_sha_short || "—"}</td>
                            <td>
                              {pr.last_run_status ? (
                                <span className={runStatusClass(pr.last_run_status)}>
                                  {pr.last_run_status}
                                </span>
                              ) : (
                                <span className="muted">—</span>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {(prsOffset > 0 || repoDetail.open_prs_has_next) && (
                    <div className="pagination">
                      <button
                        type="button"
                        className="secondary"
                        onClick={handlePrevPrPage}
                        disabled={prsOffset === 0}
                      >
                        Previous
                      </button>
                      <span className="pagination-info">
                        {repoDetail.open_prs_count !== null
                          ? `${prsOffset + 1}–${Math.min(
                              prsOffset + PRS_LIMIT,
                              repoDetail.open_prs_count
                            )} of ${repoDetail.open_prs_count}`
                          : `page ${prsOffset / PRS_LIMIT + 1}`}
                      </span>
                      <button
                        type="button"
                        className="secondary"
                        onClick={handleNextPrPage}
                        disabled={!repoDetail.open_prs_has_next}
                      >
                        Next
                      </button>
                    </div>
                  )}
                </>
              )}
            </section>

            <section className="section">
              <h2 className="section-title">
                Open Findings ({repoDetail.open_findings_count})
              </h2>
              {repoDetail.open_findings_count === 0 ? (
                <div className="card">
                  <p className="muted">No open findings in this repository.</p>
                </div>
              ) : (
                <>
                  <div className="table-container">
                    <table className="table">
                      <thead>
                        <tr>
                          <th>Severity</th>
                          <th>Title</th>
                          <th>Path</th>
                          <th>PR</th>
                        </tr>
                      </thead>
                      <tbody>
                        {repoDetail.open_findings.map((finding: RepoFindingItem) => {
                          const isHighlighted = highlightFindingId === finding.id;
                          const rowClass = isHighlighted ? "row-highlight" : "";
                          return (
                            <tr
                              key={finding.id}
                              className={rowClass}
                              id={`finding-${finding.id}`}
                            >
                              <td>
                                <span
                                  className={`severity-badge ${severityClass(finding.severity)}`}
                                >
                                  {finding.severity}
                                </span>
                              </td>
                              <td>
                                <Link
                                  className="finding-title"
                                  href={`/findings/?${new URLSearchParams({
                                    repo: selectedRepo,
                                    pr: String(finding.pull_request_number),
                                    finding: finding.id,
                                    ...(finding.owner_id ? { owner_id: finding.owner_id } : {}),
                                  })}`}
                                >
                                  {finding.title}
                                </Link>
                                <div className="muted mono text-small">{finding.stable_id}</div>
                              </td>
                              <td className="mono muted">
                                {finding.path}
                                {finding.line !== null && `:${finding.line}`}
                              </td>
                              <td>
                                <a
                                  href={`https://github.com/${selectedRepo}/pull/${finding.pull_request_number}`}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="mono"
                                >
                                  #{finding.pull_request_number}
                                </a>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>

                  {repoDetail.open_findings_count > FINDINGS_LIMIT && (
                    <div className="pagination">
                      <button
                        type="button"
                        className="secondary"
                        onClick={handlePrevPage}
                        disabled={findingsOffset === 0}
                      >
                        Previous
                      </button>
                      <span className="pagination-info">
                        {findingsOffset + 1}–
                        {Math.min(
                          findingsOffset + FINDINGS_LIMIT,
                          repoDetail.open_findings_count
                        )}{" "}
                        of {repoDetail.open_findings_count}
                      </span>
                      <button
                        type="button"
                        className="secondary"
                        onClick={handleNextPage}
                        disabled={
                          findingsOffset + FINDINGS_LIMIT >= repoDetail.open_findings_count
                        }
                      >
                        Next
                      </button>
                    </div>
                  )}
                </>
              )}
            </section>
          </>
        )}
      </Shell>
    );
  }

  return (
    <Shell user={me} pageTitle="Repositories">
      <div className="toolbar repository-toolbar">
        <div className="toolbar-left">
          <label className="toggle-label">
            <input type="checkbox" checked={hideEmptyPrs} onChange={handleToggleHideEmpty} className="toggle-input" />
            <span className="toggle-text">Hide repos without open PRs</span>
          </label>
          {lastSynced && <span className="muted" title="Oldest sync across selected spaces">Catalog synced {formatDate(lastSynced)}</span>}
        </div>
        <div className="toolbar-right">
          {spaces.length > 0 && <SpacePicker spaces={spaces} selected={filterParams} onChange={handleSpaceChange} />}
          {refreshControl}
        </div>
      </div>
      {refreshNotice}
      <SpacesNotice state={spacesState} error={spacesError} count={spaces.length} />

      {spacesState === "loaded" && spaces.length > 0 && (
        <>
          {reposState === "loading" && (
            <div className="card">
              <p className="muted">Loading repositories…</p>
            </div>
          )}

          {reposState === "error" && (
            <div className="card card-error">
              <h2>Error loading repositories</h2>
              <p className="error">{reposError}</p>
            </div>
          )}

          {reposState === "loaded" && repos.length === 0 && (
            <div className="card">
              <h2>No repositories</h2>
              <p className="muted">
                {hideEmptyPrs
                  ? "No repositories with open PRs. Turn off the filter to see other repositories."
                  : "No repositories in the selected spaces."}
              </p>
            </div>
          )}

          {reposState === "loaded" && repos.length > 0 && (
            <div className="table-container">
              <table className="table">
                <thead>
                  <tr>
                    <th>Repository</th>
                    <th>Space</th>
                    <th className="col-center">Has open PRs</th>
                    <th className="col-center">P0</th>
                    <th className="col-center">P1</th>
                    <th className="col-center">P2</th>
                    <th className="col-center">P3</th>
                    <th className="col-center">Total</th>
                    <th>Last Run</th>
                  </tr>
                </thead>
                <tbody>
                  {repos.map((repo) => (
                    <tr key={`${repo.space_id}:${repo.full_name}`}>
                      <td>
                        <button
                          type="button"
                          className="link-button repo-link"
                          onClick={() => handleRepoClick(repo)}
                        >
                          {repo.full_name}
                        </button>
                      </td>
                      <td className="muted">{spaceLabels.get(repo.space_id)}</td>
                      <td className="col-center">
                        <span
                          className={repo.has_open_prs === null ? "text-warn" : undefined}
                          title={repo.has_open_prs === null ? "Pull request data unavailable" : undefined}
                        >
                          {openPrLabel(repo)}
                        </span>
                      </td>
                      <td className="col-center">
                        <span className={repo.open_findings.P0 > 0 ? "sev-p0" : ""}>
                          {repo.open_findings.P0}
                        </span>
                      </td>
                      <td className="col-center">
                        <span className={repo.open_findings.P1 > 0 ? "sev-p1" : ""}>
                          {repo.open_findings.P1}
                        </span>
                      </td>
                      <td className="col-center">
                        <span className={repo.open_findings.P2 > 0 ? "sev-p2" : ""}>
                          {repo.open_findings.P2}
                        </span>
                      </td>
                      <td className="col-center">
                        <span className={repo.open_findings.P3 > 0 ? "sev-p3" : ""}>
                          {repo.open_findings.P3}
                        </span>
                      </td>
                      <td className="col-center">{findingsTotal(repo.open_findings)}</td>
                      <td className="muted">{formatDate(repo.last_run_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {reposState === "loaded" && (reposOffset > 0 || reposHasNext) && (
            <div className="pagination">
              <button
                type="button"
                className="secondary"
                onClick={handlePrevReposPage}
                disabled={reposOffset === 0}
              >
                Previous
              </button>
              <span className="pagination-info">
                {reposTotal !== null
                  ? `${reposOffset + 1}–${Math.min(reposOffset + REPOS_LIMIT, reposTotal)} of ${reposTotal}`
                  : `page ${reposOffset / REPOS_LIMIT + 1}`}
              </span>
              <button
                type="button"
                className="secondary"
                onClick={handleNextReposPage}
                disabled={!reposHasNext}
              >
                Next
              </button>
            </div>
          )}
        </>
      )}
    </Shell>
  );
}

export default function RepositoriesPage() {
  return (
    <Suspense
      fallback={
        <div className="login-container">
          <p className="muted">Loading…</p>
        </div>
      }
    >
      <RepositoriesContent />
    </Suspense>
  );
}
