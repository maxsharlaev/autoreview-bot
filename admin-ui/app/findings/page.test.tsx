import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AdminFindingDetail, AdminMe } from "@/lib/api";

const nav = vi.hoisted(() => ({
  params: new URLSearchParams(),
  router: { push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() },
}));

vi.mock("next/link", () => ({
  default: ({ children, href }: { children: ReactNode; href: string }) => <a href={href}>{children}</a>,
}));

vi.mock("next/navigation", () => ({
  useRouter: () => nav.router,
  usePathname: () => "/findings/",
  useSearchParams: () => nav.params,
}));

import FindingsPage from "./page";
import LoginPage from "../login/page";

const id = "2c924d56-d44e-4333-9cb3-acff1f7d88f1";
const endpoint = `/api/v1/admin/findings/${id}`;
const nextCursor = `next|2026-01-01T00:00:00+00:00|${id}`;
const finding: AdminFindingDetail = {
  id,
  stable_id: "hidden-p2",
  owner_id: "acme",
  repository: "acme/repo",
  pull_request_number: 53,
  severity: "P2",
  title: "Hidden finding",
  path: "app.py",
  line: 12,
  current_status: "open",
  status_changed_by: null,
  status_changed_at: null,
  status_reason: null,
  updated_at: "2026-01-01T00:00:00.123456Z",
  scenario: "Private scenario",
  evidence: "Private evidence",
  recommendation: "Private recommendation",
};

function mockApi(role: AdminMe["role"] = "admin", count = 1, stale = false) {
  let current = { ...finding };
  const sessionRef = crypto.randomUUID();
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    const url = new URL(path, "http://localhost");
    if (url.pathname === "/api/v1/admin/me") {
      return Response.json({ login: "operator", role, kind: "db", session_ref: sessionRef });
    }
    if (url.pathname === "/api/v1/admin/findings") {
      const statuses = url.searchParams.getAll("status");
      const visible = !statuses.length || statuses.includes(current.current_status);
      const offset = Number(url.searchParams.get("offset"));
      const { scenario: _scenario, evidence: _evidence, recommendation: _recommendation, ...summary } = current;
      return Response.json({
        items: visible ? [summary] : [], limit: 50, offset, count: visible ? count : 0,
        next_cursor: visible && count > 50 ? nextCursor : null,
      });
    }
    if (url.pathname === endpoint) return Response.json(current);
    if (url.pathname === `${endpoint}/reconcile`) {
      expect(init?.method).toBe("POST");
      const { expected_updated_at } = JSON.parse(String(init?.body));
      if (current.updated_at === expected_updated_at) {
        current = { ...current, updated_at: "2026-01-01T00:00:02.123456Z" };
      }
      return Response.json(current);
    }
    if (url.pathname === `${endpoint}/suppress`) {
      expect(init?.method).toBe("POST");
      const { status, reason, expected_updated_at } = JSON.parse(String(init?.body));
      expect(expected_updated_at).toBe(current.updated_at);
      if (stale) {
        current = {
          ...current, current_status: "false_positive", status_reason: "Already reviewed",
          status_changed_by: "another-admin", updated_at: "2026-01-01T00:00:01.123456Z",
        };
        return Response.json({ detail: "finding changed" }, { status: 409 });
      }
      current = {
        ...current, current_status: status, status_reason: reason,
        status_changed_by: "operator", updated_at: "2026-01-01T00:00:01.123456Z",
      };
      return Response.json(current);
    }
    if (url.pathname === `${endpoint}/unsuppress`) {
      expect(init?.method).toBe("POST");
      expect(JSON.parse(String(init?.body)).expected_updated_at).toBe(current.updated_at);
      current = {
        ...current, current_status: "open", status_reason: null, status_changed_by: "operator",
        updated_at: "2026-01-01T00:00:02.123456Z",
      };
      return Response.json(current);
    }
    throw new Error(`Unexpected request: ${path}`);
  });
  vi.stubGlobal("fetch", fetcher);
  return fetcher;
}

beforeEach(() => {
  nav.params = new URLSearchParams({ repo: "acme/repo", pr: "53", finding: id });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Findings", () => {
  it.each([
    ["Mark false positive", "false_positive", "False positive"],
    ["Accept risk", "accepted", "Accepted risk"],
  ])("lets an admin use %s with a reason and reopen the finding", async (action, status, label) => {
    const fetcher = mockApi();
    render(<FindingsPage />);

    expect(await screen.findByText("Private evidence")).toBeTruthy();
    expect(screen.getByText("Private scenario")).toBeTruthy();
    expect(screen.getByText("Private recommendation")).toBeTruthy();
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    expect(fetcher.mock.calls.some(([path]) => path === endpoint)).toBe(true);
    expect(fetcher.mock.calls.some(([path]) => {
      const params = new URL(path, "http://localhost").searchParams;
      return params.get("repo") === "acme/repo" && params.get("pr") === "53" && params.getAll("status").includes("open");
    })).toBe(true);

    const details = screen.getByRole("region", { name: "Finding details" });
    fireEvent.change(within(details).getByLabelText("Reason (optional)"), { target: { value: "  Reviewed by triage  " } });
    fireEvent.click(within(details).getByRole("button", { name: action }));
    expect(await screen.findByText(`Status updated to ${label}.`)).toBeTruthy();
    expect(screen.getByText("Reason: Reviewed by triage")).toBeTruthy();
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    const post = fetcher.mock.calls.find(([path]) => path === `${endpoint}/suppress`);
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({
      status, reason: "Reviewed by triage", expected_updated_at: finding.updated_at, expected_session_ref: expect.any(String),
    });

    fireEvent.click(within(details).getByRole("button", { name: "Reopen finding" }));
    expect(await screen.findByText("Status updated to Open.")).toBeTruthy();
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    expect(JSON.parse(String(fetcher.mock.calls.find(([path]) => path === `${endpoint}/unsuppress`)?.[1]?.body))).toEqual({
      expected_updated_at: "2026-01-01T00:00:01.123456Z", expected_session_ref: expect.any(String),
    });
  });

  it("shows details and filters findings without exposing status changes to a viewer", async () => {
    const fetcher = mockApi("viewer");
    render(<FindingsPage />);

    expect(await screen.findByText("Private evidence")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Mark false positive" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept risk" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reopen finding" })).toBeNull();
    expect(fetcher.mock.calls.every(([, init]) => init?.method === "GET")).toBe(true);

    fireEvent.change(screen.getByLabelText("Severity"), { target: { value: "P2" } });
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "all" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(nav.router.push).toHaveBeenCalledWith(
      "/findings/?repo=acme%2Frepo&pr=53&severity=P2&status=all"
    ));
  });

  it("keeps the selected filters when requesting another page", async () => {
    nav.params = new URLSearchParams({ repo: "acme/repo", severity: "P2", status: "all" });
    mockApi("viewer", 52);
    render(<FindingsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Next" }));
    const expected = new URLSearchParams({ repo: "acme/repo", severity: "P2", status: "all", cursor: nextCursor });
    expect(nav.router.push).toHaveBeenCalledWith(`/findings/?${expected}`);
  });

  it.each([["needs_human", "Needs human review"], ["still_open", "Still open"]])(
    "selects and requests only the %s status",
    async (status, label) => {
      const fetcher = mockApi("viewer");
      const view = render(<FindingsPage />);
      const select = await screen.findByLabelText<HTMLSelectElement>("Status");
      expect(within(select).getByRole<HTMLOptionElement>("option", { name: label }).value).toBe(status);
      fireEvent.change(select, { target: { value: status } });
      fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
      const href = `/findings/?repo=acme%2Frepo&pr=53&status=${status}`;
      expect(nav.router.push).toHaveBeenCalledWith(href);

      nav.params = new URL(href, "http://localhost").searchParams;
      view.rerender(<FindingsPage />);
      expect(screen.getByLabelText<HTMLSelectElement>("Status").value).toBe(status);
      const listStatuses = () => fetcher.mock.calls
        .map(([path]) => new URL(path, "http://localhost"))
        .filter((url) => url.pathname === "/api/v1/admin/findings")
        .map((url) => url.searchParams.getAll("status"));
      await waitFor(() => expect(listStatuses()).toContainEqual([status]));
    },
  );

  it("refreshes the open detail as well as the list for a viewer", async () => {
    nav.params.set("status", "all");
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    let accepted = false;
    const updated = { ...finding, current_status: "accepted", status_reason: "Reviewed during triage" };
    fetcher.mockImplementation(async (path, init) => {
      if (accepted && path === endpoint) return Response.json(updated);
      if (accepted && path.startsWith("/api/v1/admin/findings?")) {
        return Response.json({ items: [updated], count: 1, limit: 50, offset: 0 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    const panel = await screen.findByRole("region", { name: "Finding details" });
    await within(panel).findByText("Private evidence");
    expect(panel.textContent).toContain("Open");
    accepted = true;
    fireEvent.click(screen.getByRole("button", { name: "Refresh findings" }));

    expect(await within(await screen.findByRole("table")).findByText("Accepted risk")).toBeTruthy();
    expect(await within(panel).findByText("Reason: Reviewed during triage")).toBeTruthy();
    expect(panel.textContent).toContain("Accepted risk");
    expect(fetcher.mock.calls.filter(([path]) => path === endpoint)).toHaveLength(2);
  });

  it("preserves a draft and protects actions while refreshing an open detail", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let release!: () => void;
    const detailRefresh = new Promise<void>((resolve) => { release = resolve; });
    let detailReads = 0;
    fetcher.mockImplementation(async (path, init) => {
      if (path === endpoint && ++detailReads === 2) {
        await detailRefresh;
        return Response.json({ ...finding, evidence: "Updated evidence" });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    const reason = await screen.findByLabelText<HTMLTextAreaElement>("Reason (optional)");
    const accept = screen.getByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    fireEvent.change(reason, { target: { value: "Preserve my draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Refresh findings" }));
    expect(accept.disabled).toBe(true);
    expect(reason.value).toBe("Preserve my draft");
    release();

    expect(await screen.findByText("Updated evidence")).toBeTruthy();
    expect(reason.value).toBe("Preserve my draft");
    expect(accept.disabled).toBe(false);
  });

  it("keeps the save outcome visible after a refresh requested during that save", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let release!: () => void;
    const write = new Promise<void>((resolve) => { release = resolve; });
    let reconciled = false;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) {
        await write;
        return Response.json({ detail: "Gateway timeout" }, { status: 504 });
      }
      if (path === `${endpoint}/reconcile`) reconciled = true;
      const response = await request(path, init);
      if (path === endpoint && reconciled) {
        return Response.json({ ...await response.json(), evidence: "Evidence after reconciliation" });
      }
      return response;
    });
    render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));
    fireEvent.click(screen.getByRole("button", { name: "Refresh findings" }));
    release();

    expect(await screen.findByText("Evidence after reconciliation")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("The save could not be confirmed.");
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("offers the previous cursor when triage leaves the last page empty", async () => {
    nav.params = new URLSearchParams({ cursor: nextCursor });
    const previousCursor = nextCursor.replace("next|", "previous_inclusive|");
    const fetcher = mockApi("admin");
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      if (path.startsWith("/api/v1/admin/findings?")) {
        return Response.json({
          items: [], limit: 50, offset: 0, count: 50, previous_cursor: previousCursor, next_cursor: null,
        });
      }
      return request(path, init);
    });
    render(<FindingsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Previous" }));
    expect(nav.router.push).toHaveBeenCalledWith(`/findings/?${new URLSearchParams({ cursor: previousCursor })}`);
    expect(screen.queryByRole("button", { name: "First page" })).toBeNull();
  });

  it("starts over with the same filters when the API rejects a cursor", async () => {
    nav.params = new URLSearchParams({ repo: "acme/repo", status: "all", cursor: "truncated" });
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      if (new URL(path, "http://localhost").searchParams.get("cursor") === "truncated") {
        return Response.json({ detail: "invalid finding cursor" }, { status: 422 });
      }
      return request(path, init);
    });
    const view = render(<FindingsPage />);

    expect((await screen.findByRole("alert")).textContent).toContain("This page link is invalid");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "First page" }));
    expect(nav.router.push).toHaveBeenCalledWith("/findings/?repo=acme%2Frepo&status=all");
    nav.params.delete("cursor");
    view.rerender(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
  });

  it.each(["a rejected cursor", "an API rollback"])("keeps the bookmarked finding open when recovering from %s", async (failure) => {
    nav.params = new URLSearchParams({ repo: "acme/repo", cursor: nextCursor, finding: id });
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      if (path === endpoint) {
        return Response.json({ ...finding, current_status: "accepted", status_reason: "Earlier decision" });
      }
      if (path.startsWith("/api/v1/admin/findings?")) {
        const cursor = new URL(path, "http://localhost").searchParams.get("cursor");
        if (cursor && failure === "a rejected cursor") {
          return Response.json({ detail: "invalid finding cursor" }, { status: 422 });
        }
        const page = { items: [], limit: 50, offset: 0, count: 0 };
        return Response.json(failure === "an API rollback" ? page : {
          ...page, previous_cursor: null, next_cursor: null,
        });
      }
      return request(path, init);
    });
    const view = render(<FindingsPage />);
    const panel = await screen.findByRole("region", { name: "Finding details" });
    expect(await within(panel).findByText("Reason: Earlier decision")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "First page" }));

    const target = new URLSearchParams({ repo: "acme/repo" });
    if (failure === "an API rollback") target.set("offset", "0");
    target.set("finding", id);
    expect(nav.router.push).toHaveBeenCalledWith(`/findings/?${target}`);
    nav.params = target;
    view.rerender(<FindingsPage />);

    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Finding details" })).toBe(panel);
    expect(within(panel).getByText("Reason: Earlier decision")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === endpoint)).toHaveLength(1);
  });

  it.each(["an incompatible cursor", "a default page"])("preserves offset history after opening %s on an older API", async (entry) => {
    nav.params = new URLSearchParams({ repo: "acme/repo" });
    if (entry === "an incompatible cursor") nav.params.set("cursor", nextCursor);
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    let olderApi = true;
    fetcher.mockImplementation(async (path, init) => {
      if (path.startsWith("/api/v1/admin/findings?")) {
        const params = new URL(path, "http://localhost").searchParams;
        const offset = Number(params.get("offset"));
        if (!olderApi && params.has("cursor")) {
          return Response.json({
            items: [{ ...finding, title: "Cursor order" }], limit: 50, offset, count: 52, next_cursor: null,
          });
        }
        return Response.json({
          items: [{ ...finding, title: offset ? "Second offset page" : finding.title }],
          limit: 50, offset, count: 52,
        });
      }
      return request(path, init);
    });
    const view = render(<FindingsPage />);
    const offsetHome = "/findings/?repo=acme%2Frepo&offset=0";
    if (entry === "an incompatible cursor") {
      expect((await screen.findByRole("alert")).textContent).toContain("unavailable with the current API");
      expect(screen.queryByRole("table")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "First page" }));
      expect(nav.router.push).toHaveBeenCalledWith(offsetHome);
    } else {
      await waitFor(() => expect(nav.router.replace).toHaveBeenCalledWith(offsetHome));
      expect((await screen.findByRole<HTMLButtonElement>("button", { name: "Next" })).disabled).toBe(true);
    }

    nav.params = new URL(offsetHome, "http://localhost").searchParams;
    view.rerender(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Next" }));
    const offsetNext = "/findings/?repo=acme%2Frepo&offset=50";
    expect(nav.router.push).toHaveBeenCalledWith(offsetNext);

    olderApi = false;
    nav.params = new URL(offsetNext, "http://localhost").searchParams;
    view.rerender(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Second offset page" })).toBeTruthy();
    nav.params = new URL(offsetHome, "http://localhost").searchParams;
    view.rerender(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Cursor order" })).toBeNull();
    nav.params = new URL(offsetNext, "http://localhost").searchParams;
    view.rerender(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Second offset page" })).toBeTruthy();
  });

  it("distinguishes findings with the same title and PR by owner", async () => {
    const otherId = "6c0551b2-4ff5-4a17-bb4a-83f3f40494c8";
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      if (path.startsWith("/api/v1/admin/findings?")) {
        return Response.json({
          items: [finding, { ...finding, id: otherId, owner_id: "another-owner" }],
          limit: 50, offset: 0, count: 2,
        });
      }
      return request(path, init);
    });
    render(<FindingsPage />);

    const row = (await screen.findByText("another-owner")).closest("tr")!;
    expect(within(row).getByRole("link", { name: "Hidden finding" }).getAttribute("href")).toContain(otherId);
    expect(within(screen.getByRole("region", { name: "Finding details" })).getByText("acme")).toBeTruthy();
  });

  it.each(["detail", "mutation", "conflict refresh"])("returns to sign-in if the %s request gets a 401", async (phase) => {
    const originalQuery = nav.params.toString();
    const fetcher = mockApi("admin", 1, phase === "conflict refresh");
    const request = fetcher.getMockImplementation()!;
    let detailReads = 0;
    fetcher.mockImplementation(async (path, init) => {
      if (path === endpoint) detailReads += 1;
      if ((phase === "detail" && path === endpoint)
        || (phase === "mutation" && path === `${endpoint}/suppress`)
        || (phase === "conflict refresh" && path === endpoint && detailReads > 1)) {
        return Response.json({ detail: "Session required" }, { status: 401 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    if (phase !== "detail") fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));

    const loginQuery = new URLSearchParams({ findingsQuery: originalQuery });
    await waitFor(() => expect(nav.router.replace).toHaveBeenCalledWith(`/login/?${loginQuery}`));
    expect(screen.queryByRole("button", { name: "Accept risk" })).toBeNull();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(phase === "detail" ? 0 : 1);
  });

  it.each(["list", "details", "details after a reopen", "details reopened during the save", "details after save recovery", "viewer details after a reopen", "viewer details after a background check"])("reconciles concurrent triage when %s reads the later decision first", async (newerRead) => {
    const backgroundCheck = newerRead === "viewer details after a background check";
    const viewerTakesOver = backgroundCheck || newerRead === "viewer details after a reopen";
    const recovering = newerRead === "details after save recovery";
    const remounted = recovering || viewerTakesOver || newerRead === "details reopened during the save";
    const reopening = remounted || newerRead === "details after a reopen";
    if (!reopening) nav.params.set("status", "all");
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    const newerDecision = {
      ...finding, current_status: reopening ? "open" : "false_positive",
      status_reason: reopening ? null : "Already tracked elsewhere",
      status_changed_by: "another-admin", updated_at: "2026-01-01T00:00:01.123455Z",
    } satisfies AdminFindingDetail;
    let saved = false;
    let viewer = false;
    let submittedWrite: RequestInit | undefined;
    let observedSave = false;
    let changed = false;
    let releaseNewerRead!: () => void;
    const newerResponse = new Promise<void>((resolve) => { releaseNewerRead = resolve; });
    let releaseSave!: () => void;
    const save = new Promise<void>((resolve) => { releaseSave = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === "/api/v1/admin/me" && viewer) {
        return Response.json({ login: "observer", role: "viewer", kind: "user", session_ref: "viewer-session" });
      }
      if (remounted && path === `${endpoint}/suppress`) {
        submittedWrite = init;
        await save;
        if (backgroundCheck) return Response.json({ detail: "Gateway timeout" }, { status: 504 });
      }
      if (backgroundCheck && path === `${endpoint}/reconcile`) {
        return Response.json({ detail: "admin session changed" }, { status: 412 });
      }
      if (saved && path === endpoint) {
        if (backgroundCheck && !observedSave) {
          observedSave = true;
          return request(path, init);
        }
        if (newerRead !== "list") await newerResponse;
        if (changed) return Response.json(newerDecision);
      }
      if (saved && path.startsWith("/api/v1/admin/findings?")) {
        if (newerRead === "list") await newerResponse;
        if (changed) return Response.json({ items: [newerDecision], limit: 50, offset: 0, count: 1 });
      }
      const response = await request(path, init);
      if (path === `${endpoint}/suppress`) {
        if (recovering) return Response.json({ detail: "Gateway timeout" }, { status: 504 });
        saved = true;
      }
      if (path === `${endpoint}/reconcile`) saved = true;
      return response;
    });
    let view = render(<FindingsPage />);
    let details = await screen.findByRole("region", { name: "Finding details" });
    expect(await screen.findByRole("cell", { name: "Open" })).toBeTruthy();
    fireEvent.click(await within(details).findByRole("button", { name: "Accept risk" }));
    if (viewerTakesOver) {
      view.unmount();
      viewer = true;
      view = render(<FindingsPage />);
      details = await screen.findByRole("region", { name: "Finding details" });
      expect(await within(details).findByText(/· Open ·/)).toBeTruthy();
      releaseSave();
      if (backgroundCheck) {
        await waitFor(() => expect(fetcher.mock.calls.filter(([path]) => path === endpoint)).toHaveLength(3));
        expect(await screen.findByRole("cell", { name: "Open" })).toBeTruthy();
        expect(submittedWrite).toBeDefined();
        await request(`${endpoint}/suppress`, submittedWrite);
        saved = true;
      }
    } else if (remounted) {
      nav.params.delete("finding");
      view.rerender(<FindingsPage />);
      expect(screen.queryByRole("region", { name: "Finding details" })).toBeNull();
      nav.params.set("finding", id);
      view.rerender(<FindingsPage />);
      details = await screen.findByRole("region", { name: "Finding details" });
      expect(await within(details).findByText("Waiting for the current decision…")).toBeTruthy();
      releaseSave();
    }

    if (newerRead === "list") {
      await waitFor(() => expect(fetcher.mock.calls.filter(([path]) => path === endpoint)).toHaveLength(2));
      await waitFor(() => expect(within(details).getByRole<HTMLButtonElement>("button", { name: "Reopen finding" }).disabled).toBe(false));
      expect(within(details).getByText(/· Accepted risk ·/)).toBeTruthy();
    } else if (reopening) {
      expect(await screen.findByText("No findings match the filters.", {}, { timeout: 3_000 })).toBeTruthy();
    } else {
      expect(await screen.findByRole("cell", { name: "Accepted risk" })).toBeTruthy();
    }
    changed = true;
    releaseNewerRead();

    const label = reopening ? "Open" : "False positive";
    expect(await screen.findByRole("cell", { name: label })).toBeTruthy();
    expect(await within(details).findByText(new RegExp(`· ${label} ·`))).toBeTruthy();
    if (!reopening) expect(within(details).getByText("Reason: Already tracked elsewhere")).toBeTruthy();
    if (viewerTakesOver) {
      expect(within(details).queryByText("Status updated to Accepted risk.")).toBeNull();
      nav.params.delete("finding");
      view.rerender(<FindingsPage />);
      expect(screen.getByRole("cell", { name: "Open" })).toBeTruthy();
    } else if (recovering) {
      expect(within(details).getByRole("alert").textContent).toContain("The save could not be confirmed.");
    } else {
      expect(within(details).getByText("Status updated to Accepted risk.")).toBeTruthy();
    }
    if (backgroundCheck) {
      expect(observedSave).toBe(true);
      view.unmount();
      nav.params.set("finding", id);
      fetcher.mockImplementation(request);
      render(<FindingsPage />);
      fireEvent.click(await screen.findByRole("button", { name: "Reload details" }));
      await waitFor(() => {
        expect(screen.getByRole<HTMLButtonElement>("button", { name: "Reopen finding" }).disabled).toBe(false);
      });
    } else {
      expect(fetcher.mock.calls.filter(([path]) => path === endpoint)).toHaveLength(reopening && !remounted ? 2 : 3);
    }
  });

  it.each(["pending", "completed"])("hides another session's save feedback when the operation is %s", async (operation) => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let sessionRef = "first-session";
    let releaseSave!: () => void;
    const save = new Promise<void>((resolve) => { releaseSave = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === "/api/v1/admin/me") {
        return Response.json({ login: "operator", role: "admin", kind: "user", session_ref: sessionRef });
      }
      if (path === `${endpoint}/suppress`) await save;
      return request(path, init);
    });
    const first = render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));
    first.unmount();
    sessionRef = "second-session";
    if (operation === "completed") await act(async () => { releaseSave(); });
    render(<FindingsPage />);
    const details = await screen.findByRole("region", { name: "Finding details" });
    if (operation === "pending") {
      expect(await within(details).findByText("Waiting for the current decision…")).toBeTruthy();
      releaseSave();
    }

    expect(await within(details).findByText(/· Accepted risk ·/)).toBeTruthy();
    expect(within(details).queryByText("Status updated to Accepted risk.")).toBeNull();
  });

  it("reloads the displayed administrator after a session mismatch without replaying the decision", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let session = { login: "first-admin", session_ref: "first-session" };
    fetcher.mockImplementation(async (path, init) => {
      if (path === "/api/v1/admin/me") return Response.json({ ...session, role: "admin", kind: "user" });
      if (path === `${endpoint}/suppress` && JSON.parse(String(init?.body)).expected_session_ref !== session.session_ref) {
        return Response.json({ detail: "admin session changed" }, { status: 412 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    expect(await screen.findByText("first-admin")).toBeTruthy();
    const accept = await screen.findByRole("button", { name: "Accept risk" });
    session = { login: "second-admin", session_ref: "second-session" };
    fireEvent.click(accept);

    expect(await screen.findByText("second-admin")).toBeTruthy();
    expect(screen.getByText("Your admin session changed. Review the finding before making a decision.")).toBeTruthy();
    const nextAccept = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    await waitFor(() => expect(nextAccept.disabled).toBe(false));
    const writes = () => fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`);
    expect(writes()).toHaveLength(1);
    expect(JSON.parse(String(writes()[0][1]?.body)).expected_session_ref).toBe("first-session");
    fireEvent.click(nextAccept);
    expect(await screen.findByText("Status updated to Accepted risk.")).toBeTruthy();
    expect(JSON.parse(String(writes()[1][1]?.body)).expected_session_ref).toBe("second-session");
  });

  it("updates a viewer's open details after an administrator's pending decision settles", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let viewer = false;
    let releaseSave!: () => void;
    const save = new Promise<void>((resolve) => { releaseSave = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === "/api/v1/admin/me" && viewer) {
        return Response.json({ login: "observer", role: "viewer", kind: "user", session_ref: "viewer-session" });
      }
      if (path === `${endpoint}/suppress`) await save;
      return request(path, init);
    });
    const first = render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));
    first.unmount();
    viewer = true;
    render(<FindingsPage />);
    const details = await screen.findByRole("region", { name: "Finding details" });
    expect(await within(details).findByText(/· Open ·/)).toBeTruthy();
    releaseSave();

    expect(await within(details).findByText(/· Accepted risk ·/)).toBeTruthy();
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    expect(within(details).queryByText("Status updated to Accepted risk.")).toBeNull();
  });

  it.each([[401, false, false], [412, false, false], [412, true, false], [412, true, true]])("refreshes the viewer's list after the post-%s list read (checks expired: %s, reopen: %s)", async (status, checksExpired, reopening) => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    if (reopening) {
      await request(`${endpoint}/suppress`, {
        method: "POST", body: JSON.stringify({ status: "accepted", expected_updated_at: finding.updated_at }),
      });
    }
    const mutation = `${endpoint}/${reopening ? "unsuppress" : "suppress"}`;
    let viewer = false;
    let submittedWrite: RequestInit | undefined;
    let recoveryRejected = false;
    let postRecoveryReads = 0;
    let releaseTimeout!: () => void;
    const timedOut = new Promise<void>((resolve) => { releaseTimeout = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === "/api/v1/admin/me" && viewer) {
        return Response.json({ login: "observer", role: "viewer", kind: "user", session_ref: "viewer-session" });
      }
      if (path === mutation) {
        submittedWrite = init;
        await timedOut;
        return Response.json({ detail: "Gateway timeout" }, { status: 504 });
      }
      if (path === `${endpoint}/reconcile`) {
        recoveryRejected = true;
        return Response.json({ detail: status === 412 ? "admin session changed" : "Session required" }, { status });
      }
      const response = await request(path, init);
      if (recoveryRejected && path.startsWith("/api/v1/admin/findings?")) postRecoveryReads += 1;
      return response;
    });
    const first = render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: reopening ? "Reopen finding" : "Accept risk" }));
    first.unmount();
    viewer = true;
    const second = render(<FindingsPage />);
    const priorList = () => reopening
      ? screen.findByText("No findings match the filters.")
      : screen.findByRole("cell", { name: "Open" });
    expect(await priorList()).toBeTruthy();
    const originalStatus = reopening ? /· Accepted risk ·/ : /· Open ·/;
    expect(await within(screen.getByRole("region", { name: "Finding details" })).findByText(originalStatus)).toBeTruthy();
    nav.params.delete("finding");
    second.rerender(<FindingsPage />);
    expect(screen.queryByRole("region", { name: "Finding details" })).toBeNull();
    if (checksExpired) vi.useFakeTimers();
    try {
      await act(async () => { releaseTimeout(); });
      expect(postRecoveryReads).toBe(1);
      if (reopening) expect(screen.getByText("No findings match the filters.")).toBeTruthy();
      else expect(screen.getByRole("cell", { name: "Open" })).toBeTruthy();
      expect(submittedWrite).toBeDefined();
      if (checksExpired) {
        await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60_000); });
        expect(screen.getByText(/Some decisions may still be saving/)).toBeTruthy();
        await request(mutation, submittedWrite);
        await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Refresh findings" })); });
      }
    } finally {
      if (checksExpired) vi.useRealTimers();
    }
    if (!checksExpired) await request(mutation, submittedWrite);

    if (reopening) expect(await screen.findByRole("cell", { name: "Open" })).toBeTruthy();
    else expect(await screen.findByText("No findings match the filters.", {}, { timeout: 3_000 })).toBeTruthy();
    await waitFor(() => expect(screen.queryByText(/Some decisions may still be saving/)).toBeNull());
    expect(fetcher.mock.calls.filter(([path]) => path === mutation)).toHaveLength(1);
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/reconcile`)).toHaveLength(1);
    second.unmount();
    if (reopening) {
      expect(sessionStorage.getItem(`finding-save:${id}`)).toBe("2026-01-01T00:00:01.123456Z");
      vi.resetModules();
      const { default: ReloadedFindingsPage } = await import("./page");
      vi.useFakeTimers({ toFake: ["Date"] });
      try {
        vi.setSystemTime(Date.now() + 6 * 60_000);
        const reloaded = render(<ReloadedFindingsPage />);
        expect(await screen.findByRole("cell", { name: "Open" })).toBeTruthy();
        expect(screen.queryByText(/Some decisions may still be saving/)).toBeNull();
        reloaded.unmount();
      } finally {
        vi.useRealTimers();
      }
    }
    nav.params.set("finding", id);
    fetcher.mockImplementation(request);
    render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reload details" }));
    await waitFor(() => {
      expect(screen.getByRole<HTMLButtonElement>("button", { name: reopening ? "Accept risk" : "Reopen finding" }).disabled).toBe(false);
    });
  });

  it("reloads the current decision after a stale mutation without retrying it", async () => {
    const fetcher = mockApi("admin", 1, true);
    render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));

    expect((await screen.findByRole("alert")).textContent).toContain("This finding changed.");
    expect(screen.getByText("Reason: Already reviewed")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Accept risk" })).toBeNull();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("stops automatic checks of an unchanged finding and still allows explicit reconciliation", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) return Response.json({ detail: "Gateway timeout" }, { status: 504 });
      if (path === `${endpoint}/reconcile`) return Response.json({ detail: "Unavailable" }, { status: 503 });
      return request(path, init);
    });
    render(<FindingsPage />);
    const accept = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    await waitFor(() => expect(accept.disabled).toBe(false));
    const detailReads = () => fetcher.mock.calls.filter(([path]) => path === endpoint).length;
    const initialReads = detailReads();
    vi.useFakeTimers();
    try {
      fireEvent.click(accept);
      await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60_000 + 30_000); });
      const readsAfterWindow = detailReads();
      expect(readsAfterWindow).toBeGreaterThan(initialReads);
      await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60_000); });
      expect(detailReads()).toBe(readsAfterWindow);
      expect(accept.disabled).toBe(true);
    } finally {
      vi.useRealTimers();
    }

    fetcher.mockImplementation(request);
    fireEvent.click(screen.getByRole("button", { name: "Reload details" }));
    await waitFor(() => expect(accept.disabled).toBe(false));
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("refreshes the decision without retrying the POST after a committed save loses its response", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      const response = await request(path, init);
      if (path === `${endpoint}/suppress`) throw new TypeError("Connection lost");
      return response;
    });
    render(<FindingsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));

    expect((await screen.findByRole("alert")).textContent).toContain("The save could not be confirmed.");
    expect(screen.getByRole("button", { name: "Reopen finding" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Accept risk" })).toBeNull();
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it.each(["save", "reconciliation"])("clears a deleted finding and its actions after 404 during %s", async (phase) => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let deleted = false;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) {
        deleted = true;
        if (phase === "reconciliation") throw new TypeError("Connection lost");
      }
      if (deleted && path.startsWith("/api/v1/admin/findings?")) {
        return Response.json({ items: [], count: 0, limit: 50, offset: 0 });
      }
      if (deleted && path.startsWith(endpoint)) {
        return Response.json({ detail: "finding not found" }, { status: 404 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));

    expect((await screen.findByRole("alert")).textContent).toContain("Finding not found.");
    expect(screen.queryByRole("button", { name: "Accept risk" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Mark false positive" })).toBeNull();
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("keeps the finding and saved version when an older API has no reconciliation route", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let olderApi = true;
    let refreshUnavailable = false;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) throw new TypeError("Connection lost");
      if (olderApi && path === `${endpoint}/reconcile`) {
        return Response.json({ detail: "Not Found" }, { status: 404 });
      }
      if (refreshUnavailable && path === endpoint) {
        return Response.json({ detail: "Temporary detail failure" }, { status: 503 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    const accept = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    fireEvent.click(accept);

    expect((await screen.findByRole("alert")).textContent).toContain("The current API cannot confirm");
    expect(screen.getByText("Private evidence")).toBeTruthy();
    expect(accept.disabled).toBe(true);

    refreshUnavailable = true;
    fireEvent.click(screen.getByRole("button", { name: "Refresh findings" }));
    expect(await screen.findByText("Could not load finding: Temporary detail failure")).toBeTruthy();

    olderApi = false;
    refreshUnavailable = false;
    fireEvent.click(screen.getByRole("button", { name: "Reload details" }));
    await waitFor(() => expect(accept.disabled).toBe(false));
    expect(screen.queryByText("Could not load finding: Temporary detail failure")).toBeNull();
    const attempts = fetcher.mock.calls.filter(([path]) => path === `${endpoint}/reconcile`);
    expect(attempts).toHaveLength(2);
    expect(JSON.parse(String(attempts[1][1]?.body))).toEqual({
      expected_updated_at: finding.updated_at, expected_session_ref: expect.any(String),
    });
  });

  it.each(["expected_updated_at", "expected_session_ref"])("disables triage if an older API rejects %s without retrying the write", async (field) => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) {
        return Response.json({
          detail: [{ type: "extra_forbidden", loc: ["body", field], msg: "Extra inputs are not permitted" }],
        }, { status: 422 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    const accept = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    fireEvent.click(accept);

    expect((await screen.findByRole("alert")).textContent).toContain("requires a compatible API");
    expect(accept.disabled).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Mark false positive" }).disabled).toBe(true);
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("keeps the old controls locked and refreshes the list after a timed-out write commits", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let lateWrite: RequestInit | undefined;
    let release!: () => void;
    const waitingForCommit = new Promise<void>((resolve) => { release = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) {
        lateWrite = init;
        return Response.json({ detail: "Gateway timeout" }, { status: 504 });
      }
      if (path === `${endpoint}/reconcile`) {
        await waitingForCommit;
        await request(`${endpoint}/suppress`, lateWrite);
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    const button = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    fireEvent.click(button);

    await waitFor(() => expect(fetcher.mock.calls.some(([path]) => path === `${endpoint}/reconcile`)).toBe(true));
    expect(button.disabled).toBe(true);
    expect(screen.getByRole("link", { name: "Hidden finding" })).toBeTruthy();
    release();

    expect(await screen.findByRole("button", { name: "Reopen finding" })).toBeTruthy();
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("refreshes the Open list even if reconciliation fails and the panel closes", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let recoveryUnavailable = true;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/reconcile` && recoveryUnavailable) {
        return Response.json({ detail: "Temporary failure" }, { status: 503 });
      }
      const response = await request(path, init);
      if (path === `${endpoint}/suppress`) throw new TypeError("Connection lost");
      return response;
    });
    const view = render(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));
    expect(await screen.findByRole("button", { name: "Reload details" })).toBeTruthy();
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Accept risk" }).disabled).toBe(true);

    const detailParams = nav.params;
    nav.params = new URLSearchParams({ repo: "acme/repo", pr: "53" });
    view.rerender(<FindingsPage />);
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Refresh findings" }));
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();

    recoveryUnavailable = false;
    nav.params = detailParams;
    view.rerender(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reload details" }));
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "Reopen finding" }).disabled).toBe(false));
  });

  it("blocks stale actions after a failed reload and retains the reason draft", async () => {
    const fetcher = mockApi("admin", 1, true);
    const request = fetcher.getMockImplementation()!;
    let detailReads = 0;
    fetcher.mockImplementation(async (path, init) => {
      if (path === endpoint && ++detailReads === 2) {
        return Response.json({ detail: "Temporary failure" }, { status: 500 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    const button = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    const reason = screen.getByLabelText<HTMLTextAreaElement>("Reason (optional)");
    fireEvent.change(reason, { target: { value: "Preserve this draft" } });
    fireEvent.click(button);

    expect((await screen.findByRole("alert")).textContent).toContain("Reload its details");
    expect(button.disabled).toBe(true);
    expect(reason.value).toBe("Preserve this draft");
    fireEvent.click(await screen.findByRole("button", { name: "Reload details" }));
    expect(await screen.findByText("Reason: Already reviewed")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("disables editing the submitted reason while a save is in flight", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let release!: () => void;
    const wait = new Promise<void>((resolve) => { release = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) await wait;
      return request(path, init);
    });
    render(<FindingsPage />);
    const button = await screen.findByRole("button", { name: "Accept risk" });
    const reason = screen.getByLabelText<HTMLTextAreaElement>("Reason (optional)");
    fireEvent.change(reason, { target: { value: "Submitted reason" } });
    fireEvent.click(button);
    expect(reason.disabled).toBe(true);
    release();
    expect(await screen.findByText("Reason: Submitted reason")).toBeTruthy();
  });

  it.each(["closing the panel", "leaving Findings"])("shows read-only details during a save after %s", async (navigation) => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let release!: () => void;
    const wait = new Promise<void>((resolve) => { release = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) await wait;
      return request(path, init);
    });
    const view = render(<FindingsPage />);
    const details = await screen.findByRole("region", { name: "Finding details" });
    fireEvent.change(await within(details).findByLabelText("Reason (optional)"), { target: { value: "Reviewed" } });
    fireEvent.click(within(details).getByRole("button", { name: "Accept risk" }));

    const original = nav.params;
    if (navigation === "leaving Findings") {
      view.unmount();
    } else {
      nav.params = new URLSearchParams({ repo: "acme/repo", pr: "53" });
      view.rerender(<FindingsPage />);
    }
    expect(screen.queryByRole("region", { name: "Finding details" })).toBeNull();
    nav.params = original;
    if (navigation === "leaving Findings") render(<FindingsPage />);
    else view.rerender(<FindingsPage />);

    const reopened = await screen.findByRole("region", { name: "Finding details" });
    expect(await within(reopened).findByText("Private evidence")).toBeTruthy();
    expect(within(reopened).getByRole<HTMLButtonElement>("button", { name: "Accept risk" }).disabled).toBe(true);
    expect(fetcher.mock.calls.filter(([path]) => path === endpoint)).toHaveLength(2);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    release();

    expect(await within(reopened).findByRole("button", { name: "Reopen finding" })).toBeTruthy();
    expect(within(reopened).getByText("Reason: Reviewed")).toBeTruthy();
    expect(await screen.findByText("No findings match the filters.")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it.each(["before", "after"])("shows an unconfirmed save when the panel is reopened %s reconciliation", async (reopen) => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let release!: () => void;
    const write = new Promise<void>((resolve) => { release = resolve; });
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress`) {
        await write;
        return Response.json({ detail: "Gateway timeout" }, { status: 504 });
      }
      return request(path, init);
    });
    const view = render(<FindingsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Accept risk" }));
    const original = nav.params;
    nav.params = new URLSearchParams({ repo: "acme/repo", pr: "53" });
    view.rerender(<FindingsPage />);
    expect(screen.queryByRole("region", { name: "Finding details" })).toBeNull();
    if (reopen === "after") {
      await act(async () => { release(); });
      expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/reconcile`)).toHaveLength(1);
    }
    nav.params = original;
    view.rerender(<FindingsPage />);
    const accept = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    if (reopen === "before") {
      expect(accept.disabled).toBe(true);
      release();
    }

    expect((await screen.findByRole("alert")).textContent).toContain("The save could not be confirmed.");
    await waitFor(() => expect(accept.disabled).toBe(false));
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("times out stalled writes and retries reconciliation without submitting the decision again", async () => {
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let reconciliationAttempts = 0;
    fetcher.mockImplementation(async (path, init) => {
      if (path === `${endpoint}/suppress` ||
          (path === `${endpoint}/reconcile` && ++reconciliationAttempts === 1)) {
        const signal = init?.signal;
        if (!signal) throw new Error("Expected a request deadline");
        return new Promise<Response>((_, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    const button = await screen.findByRole<HTMLButtonElement>("button", { name: "Accept risk" });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      fireEvent.click(button);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    } finally {
      vi.useRealTimers();
    }
    expect(button.disabled).toBe(true);
    expect((await screen.findByRole("alert")).textContent).toContain("The save could not be confirmed.");
    const retry = screen.getByRole<HTMLButtonElement>("button", { name: "Reload details" });
    expect(retry.disabled).toBe(false);
    fireEvent.click(retry);
    await waitFor(() => expect(button.disabled).toBe(false));
    expect(reconciliationAttempts).toBe(2);
    expect(fetcher.mock.calls.filter(([path]) => path === `${endpoint}/suppress`)).toHaveLength(1);
  });

  it("separates the last admin action in UTC from a later automated resolution", async () => {
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    const decidedAt = "2026-01-02T04:05:06+03:00";
    fetcher.mockImplementation(async (path, init) => path === endpoint
      ? Response.json({
        ...finding,
        current_status: "resolved",
        status_changed_by: "operator",
        status_changed_at: decidedAt,
      })
      : request(path, init));
    render(<FindingsPage />);
    const time = await screen.findByText("2 Jan 2026, 01:05:06 UTC");
    expect(time.getAttribute("datetime")).toBe(decidedAt);
    expect(time.parentElement?.textContent).toContain("Last admin action by operator");
    expect(screen.getByRole("region", { name: "Finding details" }).textContent).toContain("Resolved");
  });

  it("flags an out-of-range PR filter rather than loading a wider list", async () => {
    nav.params = new URLSearchParams("repo=acme%2Frepo&pr=2147483648");
    const fetcher = mockApi("viewer");
    render(<FindingsPage />);
    expect((await screen.findByRole("alert")).textContent).toContain("2147483647");
    expect(fetcher.mock.calls.some(([path]) => path.startsWith("/api/v1/admin/findings?"))).toBe(false);
  });

  it("normalizes a whole number entered as a decimal in the PR filter", async () => {
    nav.params = new URLSearchParams();
    mockApi("viewer");
    render(<FindingsPage />);
    fireEvent.change(await screen.findByLabelText("PR number"), { target: { value: "53.0" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    expect(nav.router.push).toHaveBeenCalledWith("/findings/?pr=53");
  });

  it("offers the first page directly from an empty offset page and keeps the selected finding", async () => {
    nav.params.set("offset", "150");
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((path, init) => {
      const url = new URL(path, "http://localhost");
      if (url.pathname === "/api/v1/admin/findings" && url.searchParams.get("offset") === "150") {
        return Promise.resolve(Response.json({ items: [], count: 1, limit: 50, offset: 150 }));
      }
      return request(path, init);
    });
    const view = render(<FindingsPage />);
    const details = await screen.findByRole("region", { name: "Finding details" });
    fireEvent.click(await screen.findByRole("button", { name: "First page" }));
    const target = `/findings/?repo=acme%2Frepo&pr=53&offset=0&finding=${id}`;
    expect(nav.router.push).toHaveBeenCalledWith(target);
    nav.params = new URL(target, "http://localhost").searchParams;
    view.rerender(<FindingsPage />);
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Finding details" })).toBe(details);
  });

  it("resets an out-of-range offset to the first page", async () => {
    nav.params = new URLSearchParams("offset=2147483648");
    const fetcher = mockApi("viewer");
    render(<FindingsPage />);

    expect(await screen.findByText("Invalid page offset. Showing the first page.")).toBeTruthy();
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    const listRequest = fetcher.mock.calls.find(([path]) => path.startsWith("/api/v1/admin/findings?"));
    expect(new URL(String(listRequest?.[0]), "http://localhost").searchParams.get("offset")).toBe("0");
  });

  it("retries a temporary session check without losing the selected finding", async () => {
    const fetcher = mockApi("viewer");
    fetcher.mockImplementationOnce(async () => Response.json({ detail: "Temporary session failure" }, { status: 503 }));
    render(<FindingsPage />);

    expect((await screen.findByRole("alert")).textContent).toContain("Temporary session failure");
    fireEvent.click(screen.getByRole("button", { name: "Retry session check" }));
    expect(await screen.findByText("Private evidence")).toBeTruthy();
    expect(nav.router.replace).not.toHaveBeenCalled();
  });

  it("times out an unanswered session check and retries the bookmarked finding", async () => {
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    let stalledSignal: AbortSignal | undefined;
    fetcher.mockImplementationOnce(async (path, init) => {
      expect(path).toBe("/api/v1/admin/me");
      const signal = init?.signal;
      if (!signal) throw new Error("Expected an abort signal for the session check");
      stalledSignal = signal;
      return new Promise<Response>((_, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      render(<FindingsPage />);
      expect(screen.getByText("Checking session…")).toBeTruthy();
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    } finally {
      vi.useRealTimers();
    }
    expect(stalledSignal?.aborted).toBe(true);
    expect(screen.getByRole("alert").textContent).toContain("Request timed out.");

    fetcher.mockImplementation(request);
    fireEvent.click(screen.getByRole("button", { name: "Retry session check" }));
    expect(await screen.findByText("Private evidence")).toBeTruthy();
    expect(fetcher.mock.calls.filter(([path]) => path === "/api/v1/admin/me")).toHaveLength(2);
    expect(nav.router.replace).not.toHaveBeenCalled();
  });

  it("times out an unanswered list request and retries it with the same filters", async () => {
    nav.params = new URLSearchParams({ repo: "acme/repo", severity: "P2" });
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    let failurePending = true;
    let stalledSignal: AbortSignal | undefined;
    fetcher.mockImplementation(async (path, init) => {
      if (failurePending && path.startsWith("/api/v1/admin/findings?")) {
        failurePending = false;
        const signal = init?.signal;
        if (!signal) throw new Error("Expected an abort signal for the findings list");
        stalledSignal = signal;
        return new Promise<Response>((_, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        });
      }
      return request(path, init);
    });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      render(<FindingsPage />);
      await act(async () => {});
      expect(screen.getByText("Loading findings…")).toBeTruthy();
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    } finally {
      vi.useRealTimers();
    }
    expect(stalledSignal?.aborted).toBe(true);
    expect(screen.getByRole("alert").textContent).toContain("Could not load findings: Request timed out.");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    const urls = fetcher.mock.calls.map(([path]) => path).filter((path) => path.startsWith("/api/v1/admin/findings?"));
    expect(urls).toHaveLength(2);
    expect(urls[0]).toBe(urls[1]);
  });

  it("clears a previous failure when returning to the same list query succeeds", async () => {
    nav.params = new URLSearchParams();
    const fetcher = mockApi();
    const request = fetcher.getMockImplementation()!;
    let failed = false;
    fetcher.mockImplementation(async (path, init) => {
      if (!failed && path.startsWith("/api/v1/admin/findings?")) {
        failed = true;
        return Response.json({ detail: "Temporary failure" }, { status: 500 });
      }
      return request(path, init);
    });
    const view = render(<FindingsPage />);
    expect((await screen.findByRole("alert")).textContent).toContain("Temporary failure");

    nav.params = new URLSearchParams("status=all");
    view.rerender(<FindingsPage />);
    await screen.findByRole("link", { name: "Hidden finding" });
    nav.params = new URLSearchParams();
    view.rerender(<FindingsPage />);
    await screen.findByRole("link", { name: "Hidden finding" });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("retries the bookmarked detail without changing its owner or navigating", async () => {
    nav.params.set("owner_id", "acme");
    const detailPath = `${endpoint}?owner_id=acme`;
    const fetcher = mockApi("viewer");
    const request = fetcher.getMockImplementation()!;
    let detailLoads = 0;
    fetcher.mockImplementation(async (path, init) => {
      if (path === detailPath && ++detailLoads === 1) {
        return Response.json({ detail: "Temporarily unavailable" }, { status: 503 });
      }
      return request(path, init);
    });
    render(<FindingsPage />);
    expect((await screen.findByRole("alert")).textContent).toContain("Temporarily unavailable");
    fireEvent.click(screen.getByRole("button", { name: "Retry details" }));
    expect(await screen.findByText("Private evidence")).toBeTruthy();
    expect(detailLoads).toBe(2);
    expect(nav.router.push).not.toHaveBeenCalled();
  });

  it("opens the bookmarked finding after the operator signs in", async () => {
    const originalQuery = nav.params.toString();
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "Session required" }, { status: 401 })));
    const view = render(<FindingsPage />);
    const loginQuery = new URLSearchParams({ findingsQuery: originalQuery });
    await waitFor(() => expect(nav.router.replace).toHaveBeenCalledWith(`/login/?${loginQuery}`));
    view.unmount();

    nav.params = loginQuery;
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ ok: true, role: "viewer", kind: "db" })));
    render(<LoginPage />);
    fireEvent.change(await screen.findByLabelText("Login"), { target: { value: "operator" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "test-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(nav.router.replace).toHaveBeenCalledWith(`/findings/?${originalQuery}`));
  });
});
