"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Shell } from "@/components/Shell";
import {
  AdminApiError,
  getFinding,
  getFindings,
  getMe,
  reconcileFinding,
  suppressFinding,
  unsuppressFinding,
  type AdminFindingDetail,
  type AdminFindingList,
  type AdminFindingItem,
  type AdminMe,
  type FindingSuppression,
} from "@/lib/api";

const PAGE_SIZE = 50;
const MAX_FILTER_INTEGER = 2_147_483_647;
const SAVE_VERSION_KEY_PREFIX = "finding-save:";
const OPEN_STATUSES = ["open", "needs_human", "still_open"];
const STATUSES = {
  open: "Open",
  needs_human: "Needs human review",
  still_open: "Still open",
  accepted: "Accepted risk",
  false_positive: "False positive",
  resolved: "Resolved",
  obsolete: "Obsolete",
};
const STATUS_FILTERS = ["open", "all", "needs_human", "still_open", "accepted", "false_positive", "resolved", "obsolete"] as const;
const SEVERITIES = ["P0", "P1", "P2", "P3"];
const FINDING_ID = /^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/i;
const decisionTimeFormat = new Intl.DateTimeFormat("en-GB", {
  dateStyle: "medium", timeStyle: "medium", timeZone: "UTC",
});
type FindingOperationFeedback = {
  kind: "success" | "error" | "incompatible";
  message: string;
};
const pendingFindingSaves = new Set<string>();
const findingSaveVersions = new Map<string, string>();
const findingStatusChanges = new EventTarget();

function rememberFindingVersion(id: string, version: string | null) {
  const key = `${SAVE_VERSION_KEY_PREFIX}${id}`;
  if (version) findingSaveVersions.set(id, version);
  else findingSaveVersions.delete(id);
  try {
    if (version) sessionStorage.setItem(key, version);
    else sessionStorage.removeItem(key);
  } catch {
    // The in-memory version still protects navigation when browser storage is unavailable.
  }
}

function findingSaveVersion(id: string): string | null {
  const version = findingSaveVersions.get(id);
  try {
    return version ?? sessionStorage.getItem(`${SAVE_VERSION_KEY_PREFIX}${id}`);
  } catch {
    return version ?? null;
  }
}

function isSessionExpired(error: unknown): boolean {
  return error instanceof AdminApiError && error.status === 401;
}

function isSessionChanged(error: unknown): boolean {
  return error instanceof AdminApiError && error.status === 412 && error.message === "admin session changed";
}

function isFindingMissing(error: unknown): boolean {
  return error instanceof AdminApiError && error.status === 404 && error.message === "finding not found";
}

function rejectsVersionedTriage(error: unknown): boolean {
  if (!(error instanceof AdminApiError) || error.status !== 422) return false;
  try {
    const issues: unknown = JSON.parse(error.message);
    return Array.isArray(issues) && issues.some((issue) =>
      issue?.type === "extra_forbidden" && Array.isArray(issue.loc) &&
      issue.loc.length === 2 && issue.loc[0] === "body" &&
      ["expected_updated_at", "expected_session_ref"].includes(issue.loc[1])
    );
  } catch {
    return false;
  }
}

function statusLabel(status: string): string {
  return Object.hasOwn(STATUSES, status) ? STATUSES[status as keyof typeof STATUSES] : status;
}

function findingsHref(params: URLSearchParams): string {
  return params.size ? `/findings/?${params}` : "/findings/";
}

function positiveInteger(value: string | null): string {
  if (!value || !/^\d+$/.test(value)) return "";
  const number = Number(value);
  return Number.isSafeInteger(number) && number > 0 && number <= MAX_FILTER_INTEGER ? String(number) : "";
}

function PullLink({ finding }: { finding: AdminFindingItem }) {
  const repository = finding.repository.split("/").map(encodeURIComponent).join("/");
  return (
    <a
      href={`https://github.com/${repository}/pull/${finding.pull_request_number}`}
      target="_blank"
      rel="noopener noreferrer"
    >
      {finding.repository} #{finding.pull_request_number}
    </a>
  );
}

function FindingDetails({
  id,
  ownerId,
  canEdit,
  sessionRef,
  closeHref,
  refreshRevision,
  onSessionExpired,
  onSessionChanged,
}: {
  id: string;
  ownerId: string;
  canEdit: boolean;
  sessionRef: string | undefined;
  closeHref: string;
  refreshRevision: number;
  onSessionExpired: () => void;
  onSessionChanged: () => void;
}) {
  const [finding, setFinding] = useState<AdminFindingDetail | null>(null);
  const [loadError, setLoadError] = useState("");
  const [loadRevision, setLoadRevision] = useState(0);
  const [loadingDetails, setLoadingDetails] = useState(true);
  const [feedback, setFeedback] = useState<FindingOperationFeedback | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);

  const waitingForSave = pendingFindingSaves.has(id);
  const unconfirmed = canEdit && !waitingForSave && Boolean(findingSaveVersion(id));
  const controlsDisabled = busy || waitingForSave || loadingDetails || Boolean(loadError) ||
    unconfirmed || feedback?.kind === "incompatible" || !sessionRef;

  useEffect(() => {
    heading.current?.focus();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoadingDetails(true);
    setLoadError("");
    getFinding(id, ownerId, controller.signal)
      .then((detail) => {
        if (!controller.signal.aborted) setFinding(detail);
      })
      .catch((error: Error) => {
        if (controller.signal.aborted) return;
        if (isSessionExpired(error)) onSessionExpired();
        else {
          if (isFindingMissing(error)) {
            rememberFindingVersion(id, null);
            setFinding(null);
          }
          setLoadError(error.message);
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingDetails(false);
      });
    return () => controller.abort();
  }, [id, ownerId, onSessionExpired, loadRevision, refreshRevision]);

  function actionError(error: unknown): FindingOperationFeedback | null {
    if (isSessionExpired(error)) {
      onSessionExpired();
      return null;
    }
    if (isSessionChanged(error)) {
      onSessionChanged();
      return null;
    }
    if (isFindingMissing(error)) {
      rememberFindingVersion(id, null);
      setFinding(null);
      return { kind: "error", message: "Finding not found." };
    }
    if (rejectsVersionedTriage(error)) {
      return { kind: "incompatible", message: "Changing finding status requires a compatible API." };
    }
    return { kind: "error", message: error instanceof Error ? error.message : "Could not update finding status." };
  }

  async function checkSave(): Promise<FindingOperationFeedback | null> {
    const version = findingSaveVersion(id);
    if (!sessionRef || !version) return null;
    try {
      await reconcileFinding(id, version, sessionRef);
      rememberFindingVersion(id, null);
      return { kind: "error", message: "The save could not be confirmed. Review its current status before trying again." };
    } catch (error) {
      const result = actionError(error);
      if (result?.kind !== "error" || isFindingMissing(error)) return result;
      return { kind: "error", message: "The save could not be confirmed. Check the save before trying again." };
    }
  }

  async function saveStatus(
    action: FindingSuppression | "reopen",
    expectedUpdatedAt: string,
  ): Promise<FindingOperationFeedback | null> {
    if (!sessionRef) return null;
    rememberFindingVersion(id, expectedUpdatedAt);
    try {
      const updated = action === "reopen"
        ? await unsuppressFinding(id, expectedUpdatedAt, sessionRef)
        : await suppressFinding(id, action, reason.trim(), expectedUpdatedAt, sessionRef);
      rememberFindingVersion(id, null);
      setReason("");
      return { kind: "success", message: `Status updated to ${statusLabel(updated.current_status)}.` };
    } catch (error) {
      if (!(error instanceof AdminApiError) || error.status >= 500 || error.status === 408) return checkSave();
      rememberFindingVersion(id, null);
      if (error.status === 409) {
        return { kind: "error", message: "This finding changed. Review its current status before trying again." };
      }
      return actionError(error);
    }
  }

  async function runFindingOperation(operation: () => Promise<FindingOperationFeedback | null>) {
    if (pendingFindingSaves.has(id)) return;
    pendingFindingSaves.add(id);
    setBusy(true);
    setFeedback(null);
    try {
      setFeedback(await operation());
    } finally {
      pendingFindingSaves.delete(id);
      setLoadingDetails(true);
      setBusy(false);
      findingStatusChanges.dispatchEvent(new Event("change"));
    }
  }

  function updateStatus(action: FindingSuppression | "reopen") {
    if (!finding || controlsDisabled) return;
    void runFindingOperation(() => saveStatus(action, finding.updated_at));
  }

  const suppressed = finding?.current_status === "accepted" || finding?.current_status === "false_positive";
  const actionFeedback = feedback?.kind !== "success" ? feedback?.message : undefined;

  return (
    <section className="card finding-detail" aria-label="Finding details">
      <div className="finding-detail-heading">
        <h2 ref={heading} tabIndex={-1}>{finding?.title ?? "Finding details"}</h2>
        <Link href={closeHref}>Close details</Link>
      </div>
      {loadError && (
        <div>
          <p role="alert" className="error">Could not load finding: {loadError}</p>
          <button type="button" className="secondary" onClick={() => {
            setLoadError("");
            setLoadRevision((previous) => previous + 1);
          }}>
            Retry details
          </button>
        </div>
      )}
      {!finding && !loadError && <p role="status" className="muted">Loading finding…</p>}
      {finding && (
        <>
          <p>
            <strong>{finding.severity}</strong> · {statusLabel(finding.current_status)} · <PullLink finding={finding} />
          </p>
          <p className="muted">Owner: <code>{finding.owner_id}</code></p>
          <p className="mono muted">
            {finding.path}{finding.line !== null ? `:${finding.line}` : ""} · {finding.stable_id}
          </p>
          <h3>Scenario</h3>
          <p className="finding-text">{finding.scenario || "—"}</p>
          <h3>Evidence</h3>
          <p className="finding-text">{finding.evidence || "—"}</p>
          <h3>Recommendation</h3>
          <p className="finding-text">{finding.recommendation || "—"}</p>
          {(finding.status_changed_by || finding.status_changed_at) && (
            <p className="muted">
              {finding.status_changed_by ? `Last admin action by ${finding.status_changed_by}` : "Last admin action"}
              {finding.status_changed_at && (
                <> · <time dateTime={finding.status_changed_at}>{decisionTimeFormat.format(new Date(finding.status_changed_at))} UTC</time></>
              )}
            </p>
          )}
          {finding.status_reason && <p className="finding-text">Reason: {finding.status_reason}</p>}
          {canEdit && (
            <div className="finding-actions">
              {!sessionRef && <p role="alert">Changing finding status requires a compatible API.</p>}
              {waitingForSave && !busy && <p className="muted" role="status">Waiting for the current decision…</p>}
              {OPEN_STATUSES.includes(finding.current_status) && (
                <>
                  <label className="field-label">
                    Reason (optional)
                    <textarea value={reason} onChange={(event) => setReason(event.target.value)} maxLength={1000} disabled={busy || waitingForSave || !sessionRef} />
                  </label>
                  <div className="findings-buttons">
                    <button type="button" className="secondary" disabled={controlsDisabled} onClick={() => updateStatus("false_positive")}>
                      Mark false positive
                    </button>
                    <button type="button" className="secondary" disabled={controlsDisabled} onClick={() => updateStatus("accepted")}>
                      Accept risk
                    </button>
                  </div>
                </>
              )}
              {suppressed && (
                <button type="button" className="secondary" disabled={controlsDisabled} onClick={() => updateStatus("reopen")}>
                  Reopen finding
                </button>
              )}
              {unconfirmed && (
                <button type="button" className="secondary" disabled={loadingDetails || !sessionRef} onClick={() => void runFindingOperation(checkSave)}>
                  Check save
                </button>
              )}
            </div>
          )}
        </>
      )}
      {!loadError && (actionFeedback || unconfirmed) && (
        <p className="error" role="alert">{actionFeedback || "The save could not be confirmed. Check the save before trying again."}</p>
      )}
      {feedback?.kind === "success" && <p role="status">{feedback.message}</p>}
    </section>
  );
}

function FindingsPageContent() {
  const router = useRouter();
  const search = useSearchParams();
  const [me, setMe] = useState<AdminMe | null>(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [sessionError, setSessionError] = useState("");
  const [sessionChanged, setSessionChanged] = useState(false);
  const [sessionRevision, setSessionRevision] = useState(0);
  const expireSession = useCallback(() => setSessionExpired(true), []);
  const [revision, setRevision] = useState(0);
  const refreshFindings = useCallback(() => setRevision((previous) => previous + 1), []);
  const reloadSession = useCallback(() => {
    setMe(null);
    setSessionChanged(true);
    setSessionRevision((previous) => previous + 1);
    refreshFindings();
  }, [refreshFindings]);
  const [result, setResult] = useState<({ key: string } & (
    { page: AdminFindingList } | { error: Error }
  )) | null>(null);

  const repo = search.get("repo") ?? "";
  const ownerId = search.get("owner_id") ?? "";
  const rawPr = search.get("pr") ?? "";
  const pr = positiveInteger(rawPr);
  const invalidPr = Boolean(rawPr && !pr);
  const severity = SEVERITIES.find((value) => value === search.get("severity")) ?? "";
  const status = STATUS_FILTERS.find((value) => value === search.get("status")) ?? "open";
  const cursor = search.get("cursor") ?? "";
  const findingId = search.get("finding")?.toLowerCase() ?? "";
  const validFindingId = FINDING_ID.test(findingId);
  const urlFilters = new URLSearchParams();
  if (repo) urlFilters.set("repo", repo);
  if (ownerId) urlFilters.set("owner_id", ownerId);
  if (pr) urlFilters.set("pr", pr);
  if (severity) urlFilters.set("severity", severity);
  if (status !== "open") urlFilters.set("status", status);
  const filterKey = urlFilters.toString();
  const pageParams = new URLSearchParams(filterKey);
  if (cursor) pageParams.set("cursor", cursor);
  const query = new URLSearchParams(pageParams);
  query.delete("status");
  if (status !== "all") {
    for (const value of status === "open" ? OPEN_STATUSES : [status]) query.append("status", value);
  }
  query.set("limit", String(PAGE_SIZE));
  query.set("cursor", cursor);
  const queryString = query.toString();
  const loadKey = `${revision}:${queryString}`;
  const page = result?.key === loadKey && "page" in result ? result.page : null;
  const error = result?.key === loadKey && "error" in result ? result.error : null;
  const hasCursorPagination = page && Object.hasOwn(page, "next_cursor");
  const invalidCursor = Boolean(cursor) && (
    (error instanceof AdminApiError && error.status === 422) || Boolean(page && !hasCursorPagination)
  );
  const canReturnToStart = Boolean(cursor && page && !page.items.length && !page.previous_cursor && !page.next_cursor);
  const returnQuery = search.toString();

  useEffect(() => {
    const controller = new AbortController();
    getMe(controller.signal)
      .then((principal) => {
        if (!controller.signal.aborted) setMe(principal);
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (isSessionExpired(error)) expireSession();
        else setSessionError(error instanceof Error ? error.message : "Could not check the session.");
      });
    return () => controller.abort();
  }, [expireSession, sessionRevision]);

  useEffect(() => {
    if (sessionExpired) {
      const target = new URLSearchParams({ findingsQuery: returnQuery });
      router.replace(`/login/?${target}`);
    }
  }, [sessionExpired, returnQuery, router]);

  useEffect(() => {
    findingStatusChanges.addEventListener("change", refreshFindings);
    return () => findingStatusChanges.removeEventListener("change", refreshFindings);
  }, [refreshFindings]);

  useEffect(() => {
    if (!me || sessionExpired || invalidPr) return;
    const controller = new AbortController();
    getFindings(queryString, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setResult({ key: loadKey, page: data });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (isSessionExpired(error)) expireSession();
        else setResult({ key: loadKey, error: error instanceof Error ? error : new Error("Request failed.") });
      });
    return () => controller.abort();
  }, [me, loadKey, queryString, sessionExpired, expireSession, invalidPr]);

  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const params = new URLSearchParams();
    for (const field of ["repo", "owner_id", "pr", "severity", "status"]) {
      const rawValue = String(form.get(field) ?? "").trim();
      let value = rawValue;
      if (field === "pr" && rawValue) {
        const number = Number(rawValue);
        if (!Number.isInteger(number) || number < 1 || number > MAX_FILTER_INTEGER) return;
        value = String(number);
      }
      if (value && !(field === "status" && value === "open")) params.set(field, value);
    }
    router.push(findingsHref(params));
  }

  function goToPage(pageCursor: string | null) {
    const params = new URLSearchParams(filterKey);
    if (pageCursor) params.set("cursor", pageCursor);
    router.push(findingsHref(params));
  }

  function recoverFirstPage() {
    const params = new URLSearchParams(filterKey);
    if (validFindingId) params.set("finding", findingId);
    router.push(findingsHref(params));
  }

  if (!me || sessionExpired) {
    return (
      <div className="login-container">
        {sessionError ? (
          <div className="card">
            <p role="alert" className="error">{sessionError}</p>
            <button type="button" className="secondary" onClick={() => {
              setSessionError("");
              setSessionRevision((previous) => previous + 1);
            }}>
              Retry session check
            </button>
          </div>
        ) : <p className="muted">Checking session…</p>}
      </div>
    );
  }

  return (
    <Shell user={me} pageTitle="Findings">
      {sessionChanged && <p role="status">Your admin session changed. Review the finding before making a decision.</p>}
      <form className="toolbar findings-filters" key={`${filterKey}:${rawPr}`} onSubmit={applyFilters}>
        <label className="field-label">
          Repository
          <input type="text" name="repo" defaultValue={repo} placeholder="owner/repo" />
        </label>
        <label className="field-label">
          Owner
          <input type="text" name="owner_id" defaultValue={ownerId} />
        </label>
        <label className="field-label">
          PR number
          <input type="number" name="pr" min={1} max={MAX_FILTER_INTEGER} step={1} defaultValue={rawPr} />
        </label>
        <label className="field-label">
          Severity
          <select className="select" name="severity" defaultValue={severity}>
            <option value="">All severities</option>
            {SEVERITIES.map((value) => <option key={value}>{value}</option>)}
          </select>
        </label>
        <label className="field-label">
          Status
          <select className="select" name="status" defaultValue={status}>
            {STATUS_FILTERS.map((value) => (
              <option key={value} value={value}>{value === "all" ? "All statuses" : statusLabel(value)}</option>
            ))}
          </select>
        </label>
        <button className="primary" type="submit">Apply filters</button>
        <button className="secondary" type="button" onClick={refreshFindings}>
          Refresh findings
        </button>
      </form>

      {findingId && !validFindingId && <p className="error" role="alert">Invalid finding link.</p>}
      {validFindingId && (
        <FindingDetails
          key={`${me.session_ref ?? ""}:${ownerId}:${findingId}`}
          id={findingId}
          ownerId={ownerId}
          canEdit={me.role === "admin"}
          sessionRef={me.session_ref}
          closeHref={findingsHref(pageParams)}
          refreshRevision={revision}
          onSessionExpired={expireSession}
          onSessionChanged={reloadSession}
        />
      )}
      {invalidPr && <p className="error" role="alert">PR number must be an integer from 1 to {MAX_FILTER_INTEGER}.</p>}
      {!invalidPr && (error || invalidCursor) && (
        <div className="card">
          {invalidCursor ? (
            <>
              <p role="alert" className="error">This page link is unavailable. Open the first page to continue.</p>
              <button type="button" className="secondary" onClick={recoverFirstPage}>First page</button>
            </>
          ) : (
            <>
              <p role="alert" className="error">Could not load findings: {error?.message || "Request failed."}</p>
              <button type="button" className="secondary" onClick={refreshFindings}>
                Retry
              </button>
            </>
          )}
        </div>
      )}
      {!invalidPr && !page && !error && <p role="status" className="muted">Loading findings…</p>}
      {!invalidPr && page && !invalidCursor && (
        <>
          {!hasCursorPagination && page.count > page.items.length && (
            <p role="status">Showing {page.items.length} of {page.count} findings. Apply filters to narrow the results.</p>
          )}
          {page.items.length ? (
            <div className="table-container findings-table">
              <table className="table">
                <thead><tr><th>Severity</th><th>Finding</th><th>PR</th><th>Owner</th><th>Status</th></tr></thead>
                <tbody>
                  {page.items.map((item) => {
                    const selection = new URLSearchParams(pageParams);
                    selection.set("finding", item.id);
                    return (
                      <tr key={item.id} className={item.id === findingId ? "row-highlight" : undefined}>
                        <td><span className={`severity-badge sev-${item.severity.toLowerCase()}`}>{item.severity}</span></td>
                        <td>
                          <Link href={findingsHref(selection)}>{item.title}</Link>
                          <div className="muted mono text-small">
                            {item.path}{item.line !== null ? `:${item.line}` : ""}
                          </div>
                        </td>
                        <td><PullLink finding={item} /></td>
                        <td className="mono">{item.owner_id}</td>
                        <td>{statusLabel(item.current_status)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="muted" role="status">{page.count ? "No findings on this page." : "No findings match the filters."}</p>
          )}
          {(page.previous_cursor || page.next_cursor || canReturnToStart) && (
            <div className="pagination">
              {canReturnToStart ? (
                <button type="button" className="secondary" onClick={recoverFirstPage}>First page</button>
              ) : (
                <button type="button" className="secondary" disabled={!page.previous_cursor} onClick={() => goToPage(page.previous_cursor ?? null)}>
                  Previous
                </button>
              )}
              <span className="pagination-info">{page.count} findings</span>
              <button type="button" className="secondary" disabled={!page.next_cursor} onClick={() => goToPage(page.next_cursor ?? null)}>Next</button>
            </div>
          )}
        </>
      )}
    </Shell>
  );
}

export default function FindingsPage() {
  return <Suspense fallback={<p role="status">Loading findings…</p>}><FindingsPageContent /></Suspense>;
}
