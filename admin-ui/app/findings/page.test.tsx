import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

const id = "2c924d56-d44e-4333-9cb3-acff1f7d88f1";
const endpoint = `/api/v1/admin/findings/${id}`;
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
  scenario: "Private scenario",
  evidence: "Private evidence",
  recommendation: "Private recommendation",
};

function mockApi(role: AdminMe["role"] = "admin", count = 1) {
  let current = { ...finding };
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    const url = new URL(path, "http://localhost");
    if (url.pathname === "/api/v1/admin/me") {
      return Response.json({ login: "operator", role, kind: "db" });
    }
    if (url.pathname === "/api/v1/admin/findings") {
      const statuses = url.searchParams.getAll("status");
      const visible = !statuses.length || statuses.includes(current.current_status);
      const offset = Number(url.searchParams.get("offset"));
      const { scenario: _scenario, evidence: _evidence, recommendation: _recommendation, ...summary } = current;
      return Response.json({ items: visible ? [summary] : [], limit: 50, offset, count: visible ? count : 0 });
    }
    if (url.pathname === endpoint) return Response.json(current);
    if (url.pathname === `${endpoint}/suppress`) {
      expect(init?.method).toBe("POST");
      const { status, reason } = JSON.parse(String(init?.body));
      current = { ...current, current_status: status, status_reason: reason, status_changed_by: "operator" };
      return Response.json(current);
    }
    if (url.pathname === `${endpoint}/unsuppress`) {
      expect(init?.method).toBe("POST");
      current = { ...current, current_status: "open", status_reason: null, status_changed_by: "operator" };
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
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ status, reason: "Reviewed by triage" });

    fireEvent.click(within(details).getByRole("button", { name: "Reopen finding" }));
    expect(await screen.findByText("Status updated to Open.")).toBeTruthy();
    expect(await screen.findByRole("link", { name: "Hidden finding" })).toBeTruthy();
    expect(fetcher.mock.calls.find(([path]) => path === `${endpoint}/unsuppress`)?.[1]?.body).toBe("{}");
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
    expect(nav.router.push).toHaveBeenCalledWith("/findings/?repo=acme%2Frepo&severity=P2&status=all&offset=50");
  });
});
