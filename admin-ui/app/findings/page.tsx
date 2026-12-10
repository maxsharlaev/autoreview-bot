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
const SAVE_CHECK_INTERVAL_MS = 1_000;
const MAX_SAVE_CHECK_INTERVAL_MS = 30_000;
const SAVE_CHECK_WINDOW_MS = 5 * 60_000;
const SAVE_VERSION_KEY_PREFIX = "finding-save:";
const SAVE_CHECK_KEY_PREFIX = "finding-save-check-until:";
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
  observedStatus?: string;
};
const pendingFindingSaves = new Map<string, {
  sessionRef: string | undefined;
  result: Promise<FindingOperationFeedback | null>;
}>();
const completedFindingFeedback = new Map<string, { sessionRef: string; feedback: FindingOperationFeedback }>();
type FindingSave = { version: string; checkUntil: number; observed: boolean };
const findingSaveVersions = new Map<string, FindingSave>();
const unconfirmedSaveVersions = new Map<string, FindingSave>();
const findingStatusChanges = new EventTarget();
let restoredSaveVersions = false;

function rememberFindingVersion(id: string, version: string | null) {
  const key = `${SAVE_VERSION_KEY_PREFIX}${id}`;
  const checkKey = `${SAVE_CHECK_KEY_PREFIX}${id}`;
  const save = version ? { version, checkUntil: Date.now() + SAVE_CHECK_WINDOW_MS, observed: false } : null;
  if (save) findingSaveVersions.set(id, save);
  else {
    findingSaveVersions.delete(id);
    unconfirmedSaveVersions.delete(id);
  }
  try {
    if (save) {
      sessionStorage.setItem(key, save.version);
      sessionStorage.setItem(checkKey, String(save.checkUntil));
    } else {
      sessionStorage.removeItem(key);
      sessionStorage.removeItem(checkKey);
    }
  } catch {
    // The in-memory version still protects navigation when browser storage is unavailable.
  }
}

function findingSave(id: string): FindingSave | undefined {
  const remembered = findingSaveVersions.get(id);
  if (remembered) return remembered;
  try {
    const version = sessionStorage.getItem(`${SAVE_VERSION_KEY_PREFIX}${id}`);
    if (!version) return undefined;
    const checkKey = `${SAVE_CHECK_KEY_PREFIX}${id}`;
    const deadline = sessionStorage.getItem(checkKey);
    const observed = deadline === "observed";
    const save = {
      version,
      checkUntil: observed ? 0 : Number(deadline ?? Date.now() + SAVE_CHECK_WINDOW_MS),
      observed,
    };
    findingSaveVersions.set(id, save);
    if (deadline === null) sessionStorage.setItem(checkKey, String(save.checkUntil));
    return save;
  } catch {
    return findingSaveVersions.get(id);
  }
}

function findingSaveVersion(id: string): string | null {
  return findingSave(id)?.version ?? null;
}

function restoreUnconfirmedSaveVersions() {
  if (restoredSaveVersions) return;
  restoredSaveVersions = true;
  try {
    for (let index = 0; index < sessionStorage.length; index += 1) {
      const key = sessionStorage.key(index);
      if (!key?.startsWith(SAVE_VERSION_KEY_PREFIX)) continue;
      const id = key.slice(SAVE_VERSION_KEY_PREFIX.length);
      if (!FINDING_ID.test(id)) continue;
      const save = findingSave(id);
      if (save && !save.observed) unconfirmedSaveVersions.set(id, save);
    }
  } catch {
    // A fresh page cannot recover earlier saves if browser storage is unavailable.
  }
}

function finishSaveCheck(id: string, save: FindingSave) {
  save.observed = true;
  unconfirmedSaveVersions.delete(id);
  try {
    sessionStorage.setItem(`${SAVE_CHECK_KEY_PREFIX}${id}`, "observed");
  } catch {
    // The check stays complete until the page reloads.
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
  listedVersion,
  statusFilter,
  onListStale,
  refreshRevision,
  backgroundStatus,
  onSessionExpired,
  onSessionChanged,
}: {
  id: string;
  ownerId: string;
  canEdit: boolean;
  sessionRef: string | undefined;
  closeHref: string;
  listedVersion: string | null | undefined;
  statusFilter: (typeof STATUS_FILTERS)[number];
  onListStale: () => void;
  refreshRevision: number;
  backgroundStatus: string | undefined;
  onSessionExpired: () => void;
  onSessionChanged: () => void;
}) {
  const [finding, setFinding] = useState<AdminFindingDetail | null>(null);
  const [loadError, setLoadError] = useState("");
  const [loadRevision, setLoadRevision] = useState(0);
  const [loadingDetails, setLoadingDetails] = useState(true);
  const [feedback, setFeedback] = useState<FindingOperationFeedback | null>(null);
  const [observedStatus, setObservedStatus] = useState<string>();
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [waitingForSave, setWaitingForSave] = useState(false);
  const [stale, setStale] = useState<"conflict" | "unconfirmed" | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const mounted = useRef(false);
  const checkedVersionPair = useRef<string | undefined>(undefined);
  const controlsDisabled = busy || waitingForSave || loadingDetails || Boolean(loadError || stale) ||
    feedback?.kind === "incompatible" || (canEdit && !sessionRef);

  useEffect(() => {
    mounted.current = true;
    heading.current?.focus();
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    const pending = pendingFindingSaves.get(id);
    let controller = new AbortController();
    function loadDetails(readOnly: boolean, outcome?: FindingOperationFeedback | null, refreshedStatus = backgroundStatus) {
      const signal = controller.signal;
      setLoadError("");
      setLoadingDetails(true);
      getFinding(id, ownerId, signal)
        .then((detail) => {
          if (signal.aborted) return;
          setFinding(detail);
          if (readOnly) return;
          const completed = completedFindingFeedback.get(id);
          const displayedFeedback = canEdit && sessionRef
            ? outcome ?? (completed?.sessionRef === sessionRef ? completed.feedback : null)
            : null;
          if (displayedFeedback) {
            completedFindingFeedback.delete(id);
            setFeedback(displayedFeedback);
          }
          const status = refreshedStatus ?? displayedFeedback?.observedStatus;
          if (status !== undefined) setObservedStatus(status);
          const unconfirmed = canEdit && findingSaveVersion(id);
          setWaitingForSave(false);
          setStale(unconfirmed ? "unconfirmed" : null);
        })
        .catch((error: Error) => {
          if (signal.aborted) return;
          if (isSessionExpired(error)) onSessionExpired();
          else {
            if (isFindingMissing(error)) setFinding(null);
            setLoadError(error.message);
          }
        })
        .finally(() => {
          if (!signal.aborted) setLoadingDetails(false);
        });
    }
    if (pending) {
      setWaitingForSave(true);
      function reloadAfterSave(outcome: FindingOperationFeedback | null) {
        if (controller.signal.aborted) return;
        controller.abort();
        controller = new AbortController();
        setObservedStatus(outcome?.observedStatus);
        loadDetails(false, pending?.sessionRef === sessionRef ? outcome : null, outcome?.observedStatus);
      }
      void pending.result.then(reloadAfterSave, () => reloadAfterSave(null));
    }
    loadDetails(Boolean(pending));
    return () => controller.abort();
  }, [id, ownerId, canEdit, sessionRef, onSessionExpired, loadRevision, refreshRevision, backgroundStatus]);

  useEffect(() => {
    if (listedVersion === undefined || !finding || controlsDisabled || listedVersion === finding.updated_at) return;
    if (listedVersion === null) {
      const matchesStatus = (status: string) => statusFilter === "all" ||
        (statusFilter === "open" ? OPEN_STATUSES.includes(status) : statusFilter === status);
      if (!observedStatus || matchesStatus(observedStatus) || !matchesStatus(finding.current_status)) return;
    }
    const pair = `${listedVersion}/${finding.updated_at}`;
    if (pair === checkedVersionPair.current) return;
    checkedVersionPair.current = pair;
    // Versions are opaque. Either request may have read before the last write.
    if (listedVersion !== null) setLoadRevision((previous) => previous + 1);
    onListStale();
  }, [listedVersion, finding, controlsDisabled, onListStale, observedStatus, statusFilter]);

  function showMissingFinding() {
    rememberFindingVersion(id, null);
    setFinding(null);
    setStale(null);
    setLoadError("Finding not found.");
  }

  async function refreshStatus(outcome: "conflict" | "unconfirmed"): Promise<FindingOperationFeedback | null> {
    if (!sessionRef) return null;
    setStale(outcome);
    const message = outcome === "conflict" ? "This finding changed." : "The save could not be confirmed.";
    const save = outcome === "unconfirmed" ? findingSave(id) : undefined;
    try {
      const current = save ? await reconcileFinding(id, save.version, sessionRef) : await getFinding(id, ownerId);
      if (save) rememberFindingVersion(id, null);
      setFinding(current);
      setLoadError("");
      setStale(null);
      return {
        kind: "error", message: `${message} Review its current status before trying again.`,
        observedStatus: current.current_status,
      };
    } catch (error) {
      if (isSessionExpired(error)) {
        onSessionExpired();
        return null;
      }
      if (isSessionChanged(error)) {
        onSessionChanged();
        return null;
      }
      if (isFindingMissing(error)) {
        showMissingFinding();
        return null;
      }
      const reconciliationUnavailable = outcome === "unconfirmed" && error instanceof AdminApiError && error.status === 404;
      return {
        kind: "error",
        message: reconciliationUnavailable
          ? "The current API cannot confirm whether the save completed."
          : `${message} Reload its details before trying again.`,
      };
    } finally {
      if (save && !save.observed && findingSave(id) === save) unconfirmedSaveVersions.set(id, save);
      findingStatusChanges.dispatchEvent(new Event("change"));
    }
  }

  function runFindingOperation(operation: () => Promise<FindingOperationFeedback | null>) {
    if (busy || pendingFindingSaves.has(id)) return;
    setBusy(true);
    setFeedback(null);
    setObservedStatus(undefined);
    checkedVersionPair.current = undefined;
    const pending = operation()
      .finally(() => {
        pendingFindingSaves.delete(id);
        setBusy(false);
      })
      .then((outcome) => {
        if (mounted.current) {
          setFeedback(outcome);
          setObservedStatus(outcome?.observedStatus);
          if (outcome?.kind === "success") setLoadRevision((previous) => previous + 1);
        } else if (outcome && sessionRef) {
          completedFindingFeedback.set(id, { sessionRef, feedback: outcome });
        }
        return outcome;
      });
    pendingFindingSaves.set(id, { sessionRef, result: pending });
  }

  function updateStatus(action: FindingSuppression | "reopen") {
    if (!finding || controlsDisabled || findingSaveVersion(id)) return;
    runFindingOperation(() => saveStatus(action, finding.updated_at));
  }

  async function saveStatus(action: FindingSuppression | "reopen", expectedUpdatedAt: string): Promise<FindingOperationFeedback | null> {
    if (!sessionRef) return null;
    rememberFindingVersion(id, expectedUpdatedAt);
    try {
      const updated = action === "reopen"
        ? await unsuppressFinding(id, expectedUpdatedAt, sessionRef)
        : await suppressFinding(id, action, reason.trim(), expectedUpdatedAt, sessionRef);
      const label = statusLabel(updated.current_status);
      rememberFindingVersion(id, null);
      setFinding(updated);
      setReason("");
      findingStatusChanges.dispatchEvent(new Event("change"));
      return { kind: "success", message: `Status updated to ${label}.`, observedStatus: updated.current_status };
    } catch (error) {
      if (isSessionExpired(error)) {
        rememberFindingVersion(id, null);
        onSessionExpired();
        return null;
      } else if (isSessionChanged(error)) {
        rememberFindingVersion(id, null);
        onSessionChanged();
        return null;
      } else if (isFindingMissing(error)) {
        showMissingFinding();
        findingStatusChanges.dispatchEvent(new Event("change"));
        return null;
      } else if (error instanceof AdminApiError && error.status === 409) {
        rememberFindingVersion(id, null);
        return refreshStatus("conflict");
      } else if (!(error instanceof AdminApiError) || error.status >= 500 || error.status === 408) {
        return refreshStatus("unconfirmed");
      } else {
        rememberFindingVersion(id, null);
        if (rejectsVersionedTriage(error)) {
          return {
            kind: "incompatible",
            message: "Changing finding status requires a compatible API. Reload the page after the API is updated.",
          };
        }
        return { kind: "error", message: error.message || "Could not update finding status." };
      }
    }
  }

  const suppressed = finding?.current_status === "accepted" || finding?.current_status === "false_positive";
  const actionFeedback = feedback?.kind !== "success" ? feedback?.message : "";
  const unconfirmedFeedback = stale === "unconfirmed" && !busy && !waitingForSave
    ? "The save could not be confirmed. Reload its details before trying again."
    : "";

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
              {waitingForSave && !loadError && <p className="muted" role="status">Waiting for the current decision…</p>}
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
              {stale && (
                <button type="button" className="secondary" disabled={busy || waitingForSave || loadingDetails || !sessionRef} onClick={() => runFindingOperation(() => refreshStatus(stale))}>
                  Reload details
                </button>
              )}
            </div>
          )}
          {(actionFeedback || unconfirmedFeedback) && <p className="error" role="alert">{actionFeedback || unconfirmedFeedback}</p>}
        </>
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
  const refreshList = useCallback(() => setRevision((previous) => previous + 1), []);
  const reloadSession = useCallback(() => {
    setMe(null);
    setSessionChanged(true);
    setSessionRevision((previous) => previous + 1);
    refreshList();
  }, [refreshList]);
  const [detailRefresh, setDetailRefresh] = useState<{
    revision: number;
    statuses?: ReadonlyMap<string, string | undefined>;
  }>({ revision: 0 });
  const [saveCheckTime, setSaveCheckTime] = useState(0);
  const refreshFindings = useCallback((statuses?: ReadonlyMap<string, string | undefined>) => {
    refreshList();
    setDetailRefresh((previous) => ({ revision: previous.revision + 1, statuses }));
  }, [refreshList]);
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
  const rawOffset = search.get("offset") ?? "";
  const explicitOffset = !cursor && search.has("offset");
  const offset = cursor ? 0 : Number(positiveInteger(rawOffset));
  const invalidOffset = Boolean(!cursor && rawOffset && rawOffset !== "0" && offset === 0);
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
  else if (explicitOffset) pageParams.set("offset", String(offset));
  const query = new URLSearchParams(pageParams);
  query.delete("status");
  if (status !== "all") {
    for (const value of status === "open" ? OPEN_STATUSES : [status]) query.append("status", value);
  }
  query.set("limit", String(PAGE_SIZE));
  if (!explicitOffset) query.set("cursor", cursor);
  query.set("offset", String(offset));
  const queryString = query.toString();
  const loadKey = `${revision}:${queryString}`;
  const page = result?.key === loadKey && "page" in result ? result.page : null;
  const hasExpiredSaveChecks = Array.from(unconfirmedSaveVersions.values()).some((save) => save.checkUntil <= saveCheckTime);
  const listedVersion = page ? page.items.find((item) => item.id === findingId)?.updated_at ?? null : undefined;
  const error = result?.key === loadKey && "error" in result ? result.error : null;
  const usesCursor = page && !explicitOffset && (Object.hasOwn(page, "previous_cursor") || Object.hasOwn(page, "next_cursor"));
  const incompatibleCursor = Boolean(page && cursor && !usesCursor);
  const unmarkedLegacyPage = Boolean(page && !usesCursor && !cursor && !explicitOffset);
  const invalidCursor = cursor && error instanceof AdminApiError && error.status === 422;
  const previousOffset = page && !usesCursor ? Math.max(0, page.offset - page.limit) : 0;
  const nextOffset = page && !usesCursor ? page.offset + page.limit : 0;
  const hasPrevious = page && (usesCursor ? Boolean(page.previous_cursor) : page.offset > 0);
  const hasNext = page && (usesCursor ? Boolean(page.next_cursor) : nextOffset < page.count && nextOffset <= MAX_FILTER_INTEGER);
  const canReturnToStart = page && !page.items.length && (
    (!usesCursor && page.offset > 0 && page.offset >= page.count) ||
    (!hasPrevious && !hasNext && Boolean(cursor || offset))
  );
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
    findingStatusChanges.addEventListener("change", refreshList);
    return () => findingStatusChanges.removeEventListener("change", refreshList);
  }, [refreshList]);

  useEffect(() => {
    if (!me || sessionExpired) return;
    restoreUnconfirmedSaveVersions();
    const controller = new AbortController();
    let interval = SAVE_CHECK_INTERVAL_MS;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let checkingExpired = false;

    function scheduleCheck() {
      if (controller.signal.aborted || timer !== undefined) return;
      const now = Date.now();
      setSaveCheckTime(now);
      const deadlines = Array.from(unconfirmedSaveVersions.values(), (save) => save.checkUntil).filter((end) => end > now);
      if (deadlines.length) timer = setTimeout(checkSaves, Math.min(interval, Math.min(...deadlines) - now));
    }

    async function checkVersions(saves: [string, FindingSave][]) {
      const results = await Promise.all(saves.map(async ([id, save]) => {
        let changed: boolean;
        let status: string | undefined;
        try {
          const current = await getFinding(id, "", controller.signal);
          changed = current.updated_at !== save.version;
          status = current.current_status;
        } catch (error) {
          changed = isFindingMissing(error);
        }
        if (controller.signal.aborted || !changed || unconfirmedSaveVersions.get(id) !== save) return null;
        // Seeing a different version refreshes the page. Only reconciliation can unlock triage.
        finishSaveCheck(id, save);
        return [id, status] as const;
      }));
      const observations = results.filter((entry) => entry !== null);
      return observations.length ? new Map(observations) : null;
    }

    async function checkSaves() {
      const now = Date.now();
      const active = Array.from(unconfirmedSaveVersions).filter(([, save]) => save.checkUntil > now);
      const observations = await checkVersions(active);
      if (controller.signal.aborted) return;
      timer = undefined;
      if (observations) refreshFindings(observations);
      interval = active.some(([id]) => unconfirmedSaveVersions.has(id))
        ? Math.min(interval * 2, MAX_SAVE_CHECK_INTERVAL_MS) : SAVE_CHECK_INTERVAL_MS;
      scheduleCheck();
    }

    async function checkExpiredSaves() {
      if (checkingExpired) return;
      const now = Date.now();
      const expired = Array.from(unconfirmedSaveVersions).filter(([, save]) => save.checkUntil <= now);
      if (!expired.length) return;
      checkingExpired = true;
      const observations = await checkVersions(expired);
      checkingExpired = false;
      if (!controller.signal.aborted && observations) refreshFindings(observations);
    }

    findingStatusChanges.addEventListener("change", scheduleCheck);
    findingStatusChanges.addEventListener("check-expired", checkExpiredSaves);
    scheduleCheck();
    return () => {
      controller.abort();
      clearTimeout(timer);
      findingStatusChanges.removeEventListener("change", scheduleCheck);
      findingStatusChanges.removeEventListener("check-expired", checkExpiredSaves);
    };
  }, [me, sessionExpired, refreshFindings]);

  useEffect(() => {
    if (!unmarkedLegacyPage) return;
    const params = new URLSearchParams(returnQuery);
    params.set("offset", "0");
    router.replace(findingsHref(params));
  }, [unmarkedLegacyPage, returnQuery, router]);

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

  function goToPage(pageCursor: string | null, pageOffset?: number) {
    const params = new URLSearchParams(filterKey);
    if (pageCursor) params.set("cursor", pageCursor);
    else if (pageOffset !== undefined) params.set("offset", String(pageOffset));
    router.push(findingsHref(params));
  }

  function recoverFirstPage(useOffset: boolean) {
    const params = new URLSearchParams(filterKey);
    if (useOffset) params.set("offset", "0");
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
        <button className="secondary" type="button" onClick={() => {
          refreshFindings();
          findingStatusChanges.dispatchEvent(new Event("check-expired"));
        }}>
          Refresh findings
        </button>
      </form>

      {hasExpiredSaveChecks && <p role="status">Some decisions may still be saving. Use Refresh findings to check their current status.</p>}

      {findingId && !validFindingId && <p className="error" role="alert">Invalid finding link.</p>}
      {validFindingId && (
        <FindingDetails
          key={`${me.session_ref ?? ""}:${ownerId}:${findingId}`}
          id={findingId}
          ownerId={ownerId}
          canEdit={me.role === "admin"}
          sessionRef={me.session_ref}
          closeHref={findingsHref(pageParams)}
          listedVersion={listedVersion}
          statusFilter={status}
          onListStale={refreshList}
          refreshRevision={detailRefresh.revision}
          backgroundStatus={detailRefresh.statuses?.get(findingId)}
          onSessionExpired={expireSession}
          onSessionChanged={reloadSession}
        />
      )}
      {invalidPr && <p className="error" role="alert">PR number must be an integer from 1 to {MAX_FILTER_INTEGER}.</p>}
      {invalidOffset && <p className="muted" role="status">Invalid page offset. Showing the first page.</p>}
      {!invalidPr && (error || incompatibleCursor) && (
        <div className="card">
          {invalidCursor || incompatibleCursor ? (
            <>
              <p role="alert" className="error">
                {incompatibleCursor
                  ? "This page link is unavailable with the current API. Open the first page to continue."
                  : "This page link is invalid. Open the first page to continue."}
              </p>
              <button type="button" className="secondary" onClick={() => recoverFirstPage(incompatibleCursor)}>First page</button>
            </>
          ) : (
            <>
              <p role="alert" className="error">Could not load findings: {error?.message || "Request failed."}</p>
              <button type="button" className="secondary" onClick={() => setRevision((previous) => previous + 1)}>
                Retry
              </button>
            </>
          )}
        </div>
      )}
      {!invalidPr && !page && !error && <p role="status" className="muted">Loading findings…</p>}
      {!invalidPr && page && !incompatibleCursor && (
        <>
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
          {(hasPrevious || hasNext || canReturnToStart) && (
            <div className="pagination">
              {canReturnToStart ? (
                <button type="button" className="secondary" onClick={() => recoverFirstPage(!usesCursor)}>First page</button>
              ) : (
                <button type="button" className="secondary" disabled={!hasPrevious} onClick={() => goToPage(page.previous_cursor ?? null, usesCursor ? undefined : previousOffset)}>
                  Previous
                </button>
              )}
              <span className="pagination-info">{page.count} findings</span>
              <button type="button" className="secondary" disabled={!hasNext || unmarkedLegacyPage} onClick={() => goToPage(page.next_cursor ?? null, usesCursor ? undefined : nextOffset)}>Next</button>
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
