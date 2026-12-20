// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));

vi.mock("@/api/AxiosClient", () => ({
  getClient: () =>
    Promise.resolve({ get: getMock, post: vi.fn(), delete: vi.fn() }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("posthog-js/react", () => ({
  useFeatureFlagEnabled: () => false,
  useFeatureFlagVariantKey: () => undefined,
  usePostHog: () => undefined,
}));

import { FeatureFlagContext } from "@/hooks/useFeatureFlag";
import { WORKFLOW_TAGGING_FLAG } from "@/util/featureFlags";
import type { WorkflowApiResponse } from "./types/workflowTypes";
import { WorkflowsFlat } from "./WorkflowsFlat";

class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
(globalThis as { ResizeObserver: unknown }).ResizeObserver = MockResizeObserver;

afterEach(() => {
  cleanup();
  getMock.mockReset();
});

// The agent list is the only `/workflows` request with `only_workflows=true`.
function agentListRequests(): Array<string> {
  return getMock.mock.calls
    .filter(([url]) => url === "/workflows")
    .map(([, config]) => new URLSearchParams(config?.params ?? {}))
    .filter((params) => params.get("only_workflows") === "true")
    .map((params) => params.toString());
}

function filtersOf(query: string): string {
  const params = new URLSearchParams(query);
  ["page", "page_size", "include_total"].forEach((key) => params.delete(key));
  return params.toString();
}

function isAgentTotalRequest(url: string, params: URLSearchParams): boolean {
  return url === "/workflows" && params.get("include_total") === "true";
}

it("holds a ?tags= link while the tagging flag is pending, then requests it filtered", async () => {
  getMock.mockResolvedValue({ data: [] });
  const tagging = { current: undefined as boolean | undefined };
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const tree = () => (
    <QueryClientProvider client={client}>
      <FeatureFlagContext.Provider
        value={(flag) =>
          flag === WORKFLOW_TAGGING_FLAG ? tagging.current : undefined
        }
      >
        <MemoryRouter initialEntries={["/agents?tags=env:prod"]}>
          <WorkflowsFlat />
        </MemoryRouter>
      </FeatureFlagContext.Provider>
    </QueryClientProvider>
  );

  const view = render(tree());
  // Other queries on the page (folders, imports) settle; the agent list must not go out unfiltered.
  await waitFor(() => expect(getMock).toHaveBeenCalled());
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(agentListRequests()).toEqual([]);

  tagging.current = true;
  view.rerender(tree());

  await waitFor(() =>
    expect(
      agentListRequests().some((query) => query.includes("include_total")),
    ).toBe(true),
  );
  expect(agentListRequests().every((query) => query.includes("tags=env"))).toBe(
    true,
  );
  // The total is requested with exactly the list's filters.
  expect(new Set(agentListRequests().map(filtersOf)).size).toBe(1);
});

it("does not carry unfiltered rows into a held ?tags= link", async () => {
  const unfiltered = {
    workflow_permanent_id: "wpid_1",
    workflow_id: "w_1",
    title: "Unfiltered agent",
    is_template: false,
    folder_id: null,
    created_at: "2026-10-01T00:00:00Z",
    modified_at: "2026-10-01T00:00:00Z",
    workflow_definition: { parameters: [], blocks: [] },
  } as unknown as WorkflowApiResponse;
  getMock.mockImplementation((url: string, config?: { params?: unknown }) => {
    const params = new URLSearchParams(
      (config?.params ?? {}) as Record<string, string>,
    );
    const isAgentList =
      url === "/workflows" && params.get("only_workflows") === "true";
    return Promise.resolve({
      data: isAgentList ? [unfiltered] : [],
      headers: {},
    });
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  let navigate: (to: string) => void = () => {};
  function Navigator() {
    navigate = useNavigate();
    return null;
  }

  render(
    <QueryClientProvider client={client}>
      <FeatureFlagContext.Provider value={() => undefined}>
        <MemoryRouter initialEntries={["/agents"]}>
          <Navigator />
          <WorkflowsFlat />
        </MemoryRouter>
      </FeatureFlagContext.Provider>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Unfiltered agent")).toBeTruthy();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(
    getMock.mock.calls.some(([url, config]) =>
      isAgentTotalRequest(url, new URLSearchParams(config?.params ?? {})),
    ),
  ).toBe(true);
  // Without an X-Total-Count header the pagination row shows no range.
  expect(screen.queryByText(/\d–\d+ of /)).toBeNull();

  act(() => navigate("/agents?tags=env:prod"));

  expect(screen.queryByText("Unfiltered agent")).toBeNull();
  expect(agentListRequests()).toEqual([
    "page=1&page_size=10&only_workflows=true",
    "only_workflows=true&page=1&page_size=1&include_total=true",
  ]);
});

it("filters agents by a folder picked from the View all dialog", async () => {
  // More folders than the five shown on the page, so "Folder 15" only exists
  // in the dialog — the case where selecting it used to be a no-op.
  const folders = Array.from({ length: 30 }, (_, index) => ({
    folder_id: `fld_${index + 1}`,
    organization_id: "o_1",
    title: `Folder ${index + 1}`,
    description: null,
    workflow_count: 1,
    created_at: "2026-10-01T00:00:00Z",
    modified_at: `2026-10-01T00:00:${String(30 - index).padStart(2, "0")}Z`,
  }));
  getMock.mockImplementation((url: string, config?: { params?: unknown }) => {
    const params = new URLSearchParams(
      (config?.params ?? {}) as Record<string, string>,
    );
    if (url !== "/folders") {
      return Promise.resolve({ data: [] });
    }
    const page = Number(params.get("page") ?? "1");
    const pageSize = Number(params.get("page_size") ?? "10");
    return Promise.resolve({
      data: folders.slice((page - 1) * pageSize, page * pageSize),
    });
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={client}>
      <FeatureFlagContext.Provider value={() => undefined}>
        <MemoryRouter initialEntries={["/agents"]}>
          <WorkflowsFlat />
        </MemoryRouter>
      </FeatureFlagContext.Provider>
    </QueryClientProvider>,
  );

  fireEvent.click(await screen.findByRole("button", { name: "View all" }));
  fireEvent.click(await screen.findByText("Folder 15"));

  await waitFor(() =>
    expect(
      agentListRequests().some((query) => query.includes("folder_id=fld_15")),
    ).toBe(true),
  );
});

it("leaves empty cells blank and moves the parameters toggle into the row menu", async () => {
  const agent = {
    workflow_permanent_id: "wpid_params",
    workflow_id: "w_params",
    title: "Agent with inputs",
    is_template: false,
    folder_id: null,
    created_at: "2026-10-01T00:00:00Z",
    modified_at: "2026-10-01T00:00:00Z",
    workflow_definition: {
      parameters: [
        {
          parameter_type: "workflow",
          key: "invoice_month",
          default_value: "",
          description: null,
        },
      ],
      blocks: [],
    },
  } as unknown as WorkflowApiResponse;
  getMock.mockImplementation((url: string, config?: { params?: unknown }) => {
    const params = new URLSearchParams(
      (config?.params ?? {}) as Record<string, string>,
    );
    const isAgentList =
      url === "/workflows" && params.get("only_workflows") === "true";
    return Promise.resolve({
      data: isAgentList ? [agent] : [],
      headers: isAgentTotalRequest(url, params) ? { "x-total-count": "1" } : {},
    });
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={client}>
      <FeatureFlagContext.Provider value={() => undefined}>
        <MemoryRouter initialEntries={["/agents"]}>
          <WorkflowsFlat />
        </MemoryRouter>
      </FeatureFlagContext.Provider>
    </QueryClientProvider>,
  );

  const title = await screen.findByText("Agent with inputs");
  expect(await screen.findByText("1–1 of 1")).toBeTruthy();
  const row = title.closest("tr") as HTMLElement;
  expect(row.textContent).not.toContain("-");
  expect(screen.queryByRole("button", { name: "Show parameters" })).toBeNull();
  expect(screen.queryByRole("columnheader", { name: "Actions" })).toBeTruthy();

  fireEvent.pointerDown(
    screen.getByRole("button", { name: "Actions for Agent with inputs" }),
    { button: 0, ctrlKey: false },
  );
  fireEvent.click(
    await screen.findByRole("menuitem", { name: /Show parameters/ }),
  );
  expect(await screen.findByText("invoice_month")).toBeTruthy();
});
