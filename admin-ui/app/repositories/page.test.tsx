import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { RepoDetailResponse, RepoFindingItem } from "@/lib/api";

const nav = vi.hoisted(() => ({
  params: new URLSearchParams("space=1&repo=acme/repo&finding=find-9"),
  router: { replace: vi.fn(), push: vi.fn(), prefetch: vi.fn() },
}));

const api = vi.hoisted(() => ({
  getMe: vi.fn(),
  getSpaces: vi.fn(),
  getRepositories: vi.fn(),
  getRepositoryRefresh: vi.fn(),
  getRepoDetail: vi.fn(),
  refreshRepositorySpaces: vi.fn(),
  logout: vi.fn(),
}));

vi.mock("next/link", () => ({
  default: ({ children, href }: { children: ReactNode; href: string }) => <a href={href}>{children}</a>,
}));

vi.mock("next/navigation", () => ({
  useRouter: () => nav.router,
  usePathname: () => "/repositories/",
  useSearchParams: () => nav.params,
}));

vi.mock("@/lib/api", () => ({
  getMe: api.getMe,
  getSpaces: api.getSpaces,
  getRepositories: api.getRepositories,
  getRepositoryRefresh: api.getRepositoryRefresh,
  getRepoDetail: api.getRepoDetail,
  refreshRepositorySpaces: api.refreshRepositorySpaces,
  logout: api.logout,
}));

import RepositoriesPage from "./page";

type DetailCall = {
  repo: string;
  installationId: number | undefined;
  offset: number;
  findingId: string | null | undefined;
  signal: AbortSignal | undefined;
  resolve: (value: RepoDetailResponse) => void;
  reject: (reason: unknown) => void;
};

let calls: DetailCall[];

function finding(id: string, title: string): RepoFindingItem {
  return {
    id,
    stable_id: id,
    severity: "P2",
    title,
    path: "app.py",
    line: 1,
    pull_request_number: 4,
  };
}

function detail(overrides: Partial<RepoDetailResponse> = {}): RepoDetailResponse {
  const openFindings = overrides.open_findings ?? [];
  return {
    full_name: "acme/repo",
    open_prs: [],
    open_prs_count: 0,
    open_prs_has_next: false,
    pr_limit: 50,
    pr_offset: 0,
    open_findings: openFindings,
    open_findings_count: openFindings.length,
    limit: 50,
    offset: 0,
    ...overrides,
  };
}

function installDetailMock() {
  calls = [];
  api.getRepoDetail.mockImplementation(
    (
      _owner: string,
      repo: string,
      installationId?: number,
      _limit?: number,
      offset = 0,
      findingId?: string | null,
      signal?: AbortSignal
    ) => {
      let resolve!: (value: RepoDetailResponse) => void;
      let reject!: (reason: unknown) => void;
      const promise = new Promise<RepoDetailResponse>((res, rej) => {
        resolve = res;
        reject = rej;
      });
      calls.push({ repo, installationId, offset, findingId, signal, resolve, reject });
      return promise;
    }
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  nav.params = new URLSearchParams("space=1&repo=acme/repo&finding=find-9");
  Element.prototype.scrollIntoView = () => {};
  api.getMe.mockResolvedValue({ login: "root", role: "admin", kind: "root" });
  api.getSpaces.mockResolvedValue({
    items: [
      { id: 1, login: "acme", type: "Organization" },
      { id: 2, login: "other", type: "User" },
    ],
  });
  api.getRepositories.mockResolvedValue({ items: [] });
  api.refreshRepositorySpaces.mockResolvedValue({ id: "job-1", status: "pending" });
  api.getRepositoryRefresh.mockResolvedValue({ id: "job-1", status: "complete" });
  api.logout.mockResolvedValue(undefined);
  installDetailMock();
});

afterEach(() => {
  cleanup();
});

function findingCalls(id?: string) {
  return calls.filter((call) => (id === undefined ? Boolean(call.findingId) : call.findingId === id));
}

async function renderPage() {
  const view = render(<RepositoriesPage />);
  await screen.findByText("Searching for finding…");
  return view;
}

it.each(["complete", "failed"])("reloads the repository list after a %s refresh", async (status) => {
  nav.params = new URLSearchParams("space=1");
  let finishRefresh!: () => void;
  api.getRepositoryRefresh.mockImplementationOnce(() => new Promise((resolve) => {
    finishRefresh = () => resolve({ id: "job-1", status });
  }));
  render(<RepositoriesPage />);
  await waitFor(() => expect(api.getRepositories).toHaveBeenCalledTimes(1));

  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

  expect(api.refreshRepositorySpaces).toHaveBeenCalledOnce();
  expect(api.getRepositories).toHaveBeenCalledTimes(1);
  await waitFor(() => expect(api.getRepositoryRefresh).toHaveBeenCalledOnce());
  await act(async () => finishRefresh());
  await waitFor(() => expect(api.getRepositories).toHaveBeenCalledTimes(2));
  expect(api.getSpaces).toHaveBeenCalledTimes(2);
  if (status === "failed") expect(await screen.findByText("Repository refresh failed.")).toBeTruthy();
});

it("reloads the current repository details after a manual refresh", async () => {
  nav.params = new URLSearchParams("space=1&repo=acme/repo");
  render(<RepositoriesPage />);
  await waitFor(() => expect(calls).toHaveLength(1));
  await act(async () => calls[0].resolve(detail()));
  await screen.findByText("No open pull requests in this repository.");

  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

  await waitFor(() => expect(calls).toHaveLength(2));
  expect(calls[1].repo).toBe("repo");
  expect(api.refreshRepositorySpaces).toHaveBeenCalledOnce();
});

it("defaults to all spaces and allows selecting multiple spaces", async () => {
  nav.params = new URLSearchParams();
  const view = render(<RepositoriesPage />);
  await waitFor(() => expect(api.getRepositories.mock.calls[0]?.[0]).toEqual([]));
  fireEvent.click(screen.getByText("All spaces", { selector: "summary span" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "acme Organization" }));
  nav.params = new URLSearchParams(nav.router.replace.mock.lastCall?.[0]);
  view.rerender(<RepositoriesPage />);
  fireEvent.click(screen.getByRole("checkbox", { name: "other User" }));
  nav.params = new URLSearchParams(nav.router.replace.mock.lastCall?.[0]);
  view.rerender(<RepositoriesPage />);
  await waitFor(() => expect(api.getRepositories.mock.calls.at(-1)?.[0]).toEqual(["1", "2"]));
  expect(screen.getByText("2 selected")).toBeTruthy();
});

it("shows the space filter without Refresh for a viewer", async () => {
  nav.params = new URLSearchParams();
  api.getMe.mockResolvedValue({ login: "viewer", role: "viewer", kind: "user" });
  render(<RepositoriesPage />);
  await screen.findByText("All spaces", { selector: "summary span" });
  expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
});

describe("finding deep link", () => {
  it("locates the linked finding again after a refresh moves it to another page", async () => {
    await renderPage();
    await act(async () => calls[0].resolve(detail({
      offset: 50,
      open_findings_count: 51,
      open_findings: [finding("find-9", "Before refresh")],
    })));
    await screen.findByText("Before refresh");

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(findingCalls("find-9")).toHaveLength(2));
    await act(async () => calls[1].resolve(detail({
      offset: 0,
      open_findings: [finding("find-9", "After refresh")],
    })));

    await screen.findByText("After refresh");
    expect(document.getElementById("finding-find-9")?.className).toContain("row-highlight");
    expect(calls).toHaveLength(2);
  });

  it("links repository findings to the standalone detail with PR filters", async () => {
    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    const id = "2c924d56-d44e-4333-9cb3-acff1f7d88f1";
    render(<RepositoriesPage />);
    await waitFor(() => expect(calls).toHaveLength(1));

    await act(async () => {
      calls[0]?.resolve(detail({ open_findings: [{ ...finding(id, "Finding to triage"), owner_id: "acme-config" }] }));
    });
    const link = await screen.findByRole("link", { name: "Finding to triage" });
    expect(link.getAttribute("href")).toBe(`/findings/?repo=acme%2Frepo&pr=4&finding=${id}&owner_id=acme-config`);
  });

  it("requests repo detail once after the searching re-render", async () => {
    await renderPage();
    expect(findingCalls("find-9")).toHaveLength(1);
    await act(async () => {
      await Promise.resolve();
    });
    expect(findingCalls("find-9")).toHaveLength(1);
    expect(calls[0]?.signal).toBeInstanceOf(AbortSignal);
    expect(calls[0]?.signal?.aborted).toBe(false);
  });

  it("highlights a finding already on the loaded page without another request", async () => {
    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    const view = render(<RepositoriesPage />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]?.findingId).toBeFalsy();

    await act(async () => {
      calls[0]?.resolve(detail({ open_findings: [finding("find-9", "Already here")] }));
    });
    expect(await screen.findByText("Already here")).toBeTruthy();

    nav.params = new URLSearchParams("space=1&repo=acme/repo&finding=find-9");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => {
      expect(document.getElementById("finding-find-9")?.className).toContain("row-highlight");
    });
    expect(screen.queryByText("Searching for finding…")).toBeNull();
    expect(findingCalls()).toHaveLength(0);
    expect(calls).toHaveLength(1);
  });

  it("aborts the in-flight lookup and ignores its response when the finding changes", async () => {
    const view = await renderPage();
    const first = calls[0];
    expect(first).toBeDefined();

    nav.params = new URLSearchParams("space=1&repo=acme/repo&finding=find-2");
    view.rerender(<RepositoriesPage />);
    await waitFor(() => expect(findingCalls("find-2")).toHaveLength(1));

    expect(first?.signal?.aborted).toBe(true);
    expect(findingCalls("find-9")).toHaveLength(1);

    await act(async () => {
      first?.resolve(detail({ open_findings: [finding("find-9", "Stale title")] }));
    });
    expect(screen.queryByText("Stale title")).toBeNull();

    await act(async () => {
      findingCalls("find-2")[0]?.resolve(detail({ open_findings: [finding("find-2", "Fresh title")] }));
    });
    expect(await screen.findByText("Fresh title")).toBeTruthy();
    expect(findingCalls("find-9")).toHaveLength(1);
    expect(findingCalls("find-2")).toHaveLength(1);
  });

  it("aborts the in-flight lookup when the repository changes", async () => {
    const view = await renderPage();
    const first = calls[0];

    nav.params = new URLSearchParams("space=1&repo=acme/other&finding=find-9");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => expect(calls.some((call) => call.repo === "other")).toBe(true));
    expect(first?.signal?.aborted).toBe(true);
    expect(calls.filter((call) => call.repo === "repo" && call.findingId === "find-9")).toHaveLength(1);
    expect(calls.filter((call) => call.repo === "other" && call.findingId === "find-9")).toHaveLength(1);
  });

  it("aborts the in-flight lookup when the space changes", async () => {
    const view = await renderPage();
    const first = calls[0];

    nav.params = new URLSearchParams("space=2&repo=acme/repo&finding=find-9");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => expect(calls.some((call) => call.installationId === 2)).toBe(true));
    expect(first?.signal?.aborted).toBe(true);
    expect(calls.filter((call) => call.installationId === 1 && call.findingId === "find-9")).toHaveLength(1);
    expect(calls.filter((call) => call.installationId === 2 && call.findingId === "find-9")).toHaveLength(1);
  });

  it("does not show an error or reload page 0 when the lookup is aborted", async () => {
    await renderPage();
    await act(async () => {
      calls[0]?.reject(Object.assign(new Error("The operation was aborted"), { name: "AbortError" }));
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(screen.queryByText(/Failed to search/)).toBeNull();
    expect(calls.filter((call) => !call.findingId)).toHaveLength(0);
    expect(findingCalls("find-9")).toHaveLength(1);
  });

  it("marks the finding found when the lookup page contains it", async () => {
    await renderPage();
    await act(async () => {
      calls[0]?.resolve(
        detail({
          offset: 50,
          open_findings: [finding("find-9", "Target")],
          open_findings_count: 120,
        })
      );
    });

    expect(await screen.findByText("Target")).toBeTruthy();
    expect(document.getElementById("finding-find-9")?.className).toContain("row-highlight");
    expect(screen.queryByText(/was not found in open findings/)).toBeNull();
    expect(screen.queryByText(/Failed to search/)).toBeNull();
    expect(findingCalls("find-9")).toHaveLength(1);
  });

  it("reports not_found without treating it as an error", async () => {
    await renderPage();
    await act(async () => {
      calls[0]?.resolve(detail({ open_findings: [finding("other", "Other")] }));
    });

    expect(await screen.findByText(/was not found in open findings/)).toBeTruthy();
    expect(screen.queryByText(/Failed to search/)).toBeNull();
    expect(await screen.findByText("Other")).toBeTruthy();
    expect(calls).toHaveLength(1);
  });

  it("reports a lookup error and falls back to page 0", async () => {
    await renderPage();
    await act(async () => {
      calls[0]?.reject(new Error("github down"));
    });

    await waitFor(() => expect(calls.filter((call) => !call.findingId)).toHaveLength(1));
    expect(findingCalls("find-9")).toHaveLength(1);
    expect(calls.find((call) => !call.findingId)?.offset).toBe(0);

    await act(async () => {
      calls.find((call) => !call.findingId)?.resolve(detail());
    });
    expect(await screen.findByText(/Failed to search for finding/)).toBeTruthy();
    expect(screen.getByText("github down")).toBeTruthy();
    expect(screen.queryByText(/was not found in open findings/)).toBeNull();
  });

  it("does not repeat the lookup or reload its page when paginating after found", async () => {
    await renderPage();
    await act(async () => {
      calls[0]?.resolve(
        detail({
          offset: 50,
          open_findings: [finding("find-9", "Target")],
          open_findings_count: 120,
        })
      );
    });
    expect(await screen.findByText("Target")).toBeTruthy();
    expect(findingCalls("find-9")).toHaveLength(1);
    expect(calls.filter((call) => call.offset === 50 && !call.findingId)).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() => expect(calls.some((call) => call.offset === 100 && !call.findingId)).toBe(true));
    expect(findingCalls("find-9")).toHaveLength(1);
    expect(calls.filter((call) => call.offset === 50 && !call.findingId)).toHaveLength(0);
  });

  it("looks the finding up again when the same link is reopened after paging away", async () => {
    const view = await renderPage();
    await act(async () => {
      calls[0]?.resolve(
        detail({
          offset: 50,
          open_findings: [finding("find-9", "Target")],
          open_findings_count: 120,
        })
      );
    });
    expect(await screen.findByText("Target")).toBeTruthy();

    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    view.rerender(<RepositoriesPage />);
    await act(async () => {
      await Promise.resolve();
    });

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(calls.some((call) => call.offset === 100 && !call.findingId)).toBe(true));
    await act(async () => {
      calls.find((call) => call.offset === 100 && !call.findingId)?.resolve(
        detail({
          offset: 100,
          open_findings: [finding("other", "Elsewhere")],
          open_findings_count: 120,
        })
      );
    });
    expect(await screen.findByText("Elsewhere")).toBeTruthy();

    nav.params = new URLSearchParams("space=1&repo=acme/repo&finding=find-9");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => expect(findingCalls("find-9")).toHaveLength(2));
    await act(async () => {
      findingCalls("find-9")[1]?.resolve(
        detail({
          offset: 50,
          open_findings: [finding("find-9", "Target")],
          open_findings_count: 120,
        })
      );
    });
    expect(await screen.findByText("Target")).toBeTruthy();
    expect(document.getElementById("finding-find-9")?.className).toContain("row-highlight");
  });

  it("does not look the finding up again when the same link returns to its current page", async () => {
    const view = await renderPage();
    await act(async () => {
      calls[0]?.resolve(
        detail({
          offset: 50,
          open_findings: [finding("find-9", "Target")],
          open_findings_count: 120,
        })
      );
    });
    expect(await screen.findByText("Target")).toBeTruthy();

    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    view.rerender(<RepositoriesPage />);
    nav.params = new URLSearchParams("space=1&repo=acme/repo&finding=find-9");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => {
      expect(document.getElementById("finding-find-9")?.className).toContain("row-highlight");
    });
    expect(findingCalls("find-9")).toHaveLength(1);
    expect(screen.queryByText("Searching for finding…")).toBeNull();
  });
});

describe("repository deep link without spaces", () => {
  it("shows the spaces error instead of a blank repository page", async () => {
    api.getSpaces.mockRejectedValue(new Error("github down"));
    render(<RepositoriesPage />);

    expect(await screen.findByText("Error loading spaces")).toBeTruthy();
    expect(screen.getByText("github down")).toBeTruthy();
    expect(screen.queryByText("Searching for finding…")).toBeNull();
  });

  it("shows the empty-spaces message instead of a blank repository page", async () => {
    api.getSpaces.mockResolvedValue({ items: [] });
    render(<RepositoriesPage />);

    expect(await screen.findByText("No spaces found")).toBeTruthy();
    expect(screen.queryByText("Searching for finding…")).toBeNull();
  });
});

describe("repository list loads", () => {
  it("requests the repository page once when leaving a repository", async () => {
    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    const view = render(<RepositoriesPage />);
    await waitFor(() => expect(api.getSpaces).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(api.getRepositories).not.toHaveBeenCalled();

    nav.params = new URLSearchParams("space=1");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => expect(api.getRepositories).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(api.getSpaces).toHaveBeenCalledTimes(1);
    expect(api.getRepositories).toHaveBeenCalledTimes(1);
    const first = api.getRepositories.mock.calls[0] as unknown[];
    expect(first[4]).toBeInstanceOf(AbortSignal);
  });

  it("aborts the in-flight repository page when the space changes", async () => {
    nav.params = new URLSearchParams("space=1");
    let firstSignal: AbortSignal | undefined;
    api.getRepositories.mockImplementation(
      (_ids: string[], _hide?: boolean, _limit?: number, _offset?: number, signal?: AbortSignal) => {
        firstSignal ??= signal;
        return new Promise(() => {});
      }
    );
    const view = render(<RepositoriesPage />);
    await waitFor(() => expect(api.getRepositories).toHaveBeenCalledTimes(1));
    expect(firstSignal?.aborted).toBe(false);

    nav.params = new URLSearchParams("space=2");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => expect(api.getRepositories).toHaveBeenCalledTimes(2));
    expect(firstSignal?.aborted).toBe(true);
  });
});

describe("repository detail follows the space", () => {
  it("pins a bookmark opened from the default space to that space", async () => {
    nav.params = new URLSearchParams();
    api.getSpaces.mockResolvedValue({ items: [
      { id: 1, login: "acme", type: "Organization" },
      { id: "pat:personal", login: "personal", type: "PAT" },
    ] });
    api.getRepositories.mockResolvedValue({
      items: [{
        full_name: "acme/repo", space_id: 1, open_pr_count: 1, has_open_prs: true,
        open_findings: { P0: 0, P1: 0, P2: 0, P3: 0 }, last_run_at: null,
      }],
      limit: 50, offset: 0, has_next: false, total_count: 1,
    });
    const view = render(<RepositoriesPage />);
    fireEvent.click(await screen.findByRole("button", { name: "acme/repo" }));
    const bookmark = nav.router.push.mock.lastCall?.[0];
    expect(new URLSearchParams(bookmark).get("space")).toBe("1");

    view.unmount();
    nav.params = new URLSearchParams(bookmark);
    api.getSpaces.mockResolvedValue({
      items: [{ id: "pat:personal", login: "personal", type: "PAT" }],
      warning: "GitHub App spaces are temporarily unavailable.",
    });
    render(<RepositoriesPage />);
    expect((await screen.findByRole("alert")).textContent).toBe("The selected space is unavailable.");
    expect(api.getRepoDetail).not.toHaveBeenCalled();
  });

  it("does not switch a link pinned to an unavailable App space", async () => {
    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    api.getSpaces.mockResolvedValue({
      items: [{ id: "pat:personal", login: "personal", type: "PAT" }],
      warning: "GitHub App spaces are temporarily unavailable.",
    });

    render(<RepositoriesPage />);

    expect((await screen.findByRole("alert")).textContent).toBe("The selected space is unavailable.");
    expect(api.getRepoDetail).not.toHaveBeenCalled();
  });

  it("lets the catalog resolve a legacy repository link without a space", async () => {
    nav.params = new URLSearchParams("repo=acme/repo");
    api.getSpaces.mockResolvedValue({ items: [
      { id: 1, login: "Alphabetically first", type: "Organization" },
      { id: "pat:personal", login: "Personal", type: "PAT" },
    ] });
    render(<RepositoriesPage />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].installationId).toBeUndefined();
    await act(async () => calls[0].resolve(detail({ space_id: "pat:personal" })));
    expect(await screen.findByText("Personal")).toBeTruthy();
  });

  it("reloads the same repository when the space changes", async () => {
    nav.params = new URLSearchParams("space=1&repo=acme/repo");
    const view = render(<RepositoriesPage />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]?.installationId).toBe(1);

    await act(async () => {
      calls[0]?.resolve(
        detail({
          open_prs: [
            { number: 1, title: "Space one pull", head_sha_short: "abc1234", last_run_status: null },
          ],
        })
      );
    });
    expect(await screen.findByText("Space one pull")).toBeTruthy();

    nav.params = new URLSearchParams("space=2&repo=acme/repo");
    view.rerender(<RepositoriesPage />);

    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1]?.installationId).toBe(2);
    expect(screen.queryByText("Space one pull")).toBeNull();

    await act(async () => {
      calls[1]?.resolve(
        detail({
          open_prs: [
            { number: 2, title: "Space two pull", head_sha_short: "def5678", last_run_status: null },
          ],
        })
      );
    });
    expect(await screen.findByText("Space two pull")).toBeTruthy();
  });
});
