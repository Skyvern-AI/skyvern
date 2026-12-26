// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { Status } from "@/api/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { WorkflowPermanentIdContext } from "@/routes/workflows/WorkflowPermanentIdContext";
import { ActiveOrgContext } from "@/store/ActiveOrgContext";
import { useRunPaneViewStore } from "@/store/useRunPaneViewStore";

import { useWorkflowRunWithWorkflowQuery } from "../../hooks/useWorkflowRunWithWorkflowQuery";
import { StudioPaneDefaultsProvider } from "../StudioPaneDefaults";
import { RunResults } from "./RunResults";

type FakeRun = {
  workflow_run_id: string;
  workflow_permanent_id: string;
  status: Status;
  created_at: string;
  finished_at: string | null;
  outputs: unknown;
};
type HeldRead = { runId: string; release: () => void };

const server = vi.hoisted(() => ({
  runs: [] as Array<FakeRun>,
  failing: new Set<string>(),
  detailWorkflow: {} as Record<string, string>,
  holdReads: false,
  held: [] as Array<HeldRead>,
  started: [] as Array<string>,
  peak: 0,
}));

function detail(run: FakeRun) {
  return {
    ...run,
    errors: null,
    downloaded_files: null,
    downloaded_file_urls: null,
    task_v2: null,
    webhook_failure_reason: null,
    workflow: {
      workflow_permanent_id:
        server.detailWorkflow[run.workflow_run_id] ?? run.workflow_permanent_id,
      workflow_definition: {
        blocks: [
          { label: "api", block_type: "http_request", next_block_label: null },
        ],
      },
    },
  };
}

async function get(url: string, config?: { params?: URLSearchParams }) {
  if (url === "/workflows") return { data: [] };
  const listed = url.match(/^\/workflows\/([^/]+)\/runs$/);
  if (listed) {
    const statuses = config?.params?.getAll("status") ?? [];
    return {
      data: server.runs
        .filter(
          (run) =>
            run.workflow_permanent_id === listed[1] &&
            (statuses.length === 0 || statuses.includes(run.status)),
        )
        .sort((a, b) => b.created_at.localeCompare(a.created_at))
        .slice(0, Number(config?.params?.get("page_size"))),
    };
  }
  const runId = url.split("/").pop() ?? "";
  server.started.push(runId);
  if (server.holdReads) {
    await new Promise<void>((resolve) => {
      server.held.push({ runId, release: resolve });
      server.peak = Math.max(server.peak, server.held.length);
    });
  }
  const run = server.runs.find((row) => row.workflow_run_id === runId);
  if (!run || server.failing.has(runId)) throw new Error("read failed");
  return { data: detail(run) };
}

vi.mock("@/api/AxiosClient", () => ({ getClient: async () => ({ get }) }));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));

Element.prototype.scrollIntoView = () => {};
Element.prototype.hasPointerCapture = () => false;
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

function seedRun(
  runId: string,
  minute: number,
  outputs: unknown,
  overrides: Partial<FakeRun> = {},
) {
  const time = `2026-01-01T10:${String(minute).padStart(2, "0")}:00Z`;
  server.runs.push({
    workflow_run_id: runId,
    workflow_permanent_id: "wpid_a",
    status: Status.Completed,
    created_at: time,
    finished_at: time,
    outputs,
    ...overrides,
  });
}

async function release(runId: string) {
  const index = server.held.findIndex((read) => read.runId === runId);
  const [read] = server.held.splice(index, 1);
  await act(async () => {
    read?.release();
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
}

function InspectedRun({ runId }: { runId: string }) {
  useWorkflowRunWithWorkflowQuery({ workflowRunId: runId });
  return null;
}

function renderResults({
  inspectedRunId,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
}: {
  inspectedRunId?: string;
  queryClient?: QueryClient;
} = {}) {
  const ui = (organizationId: string, workflowPermanentId: string) => (
    <QueryClientProvider client={queryClient}>
      <ActiveOrgContext.Provider value={organizationId}>
        <WorkflowPermanentIdContext.Provider value={workflowPermanentId}>
          <MemoryRouter initialEntries={["/?panes=overview&view=results"]}>
            <StudioPaneDefaultsProvider hasBlocks={true}>
              <TooltipProvider>
                {inspectedRunId ? (
                  <InspectedRun runId={inspectedRunId} />
                ) : null}
                <section aria-label="Results">
                  <RunResults />
                </section>
              </TooltipProvider>
            </StudioPaneDefaultsProvider>
          </MemoryRouter>
        </WorkflowPermanentIdContext.Provider>
      </ActiveOrgContext.Provider>
    </QueryClientProvider>
  );
  const view = render(ui("org_a", "wpid_a"));
  return {
    ...view,
    switchTo: (organizationId: string, workflowPermanentId: string) =>
      view.rerender(ui(organizationId, workflowPermanentId)),
  };
}

async function openSelect(name: string) {
  fireEvent.keyDown(await screen.findByRole("combobox", { name }), {
    key: "Enter",
  });
  return screen.findByRole("listbox");
}

async function choose(name: string, option: string | RegExp) {
  const listbox = await openSelect(name);
  fireEvent.keyDown(within(listbox).getByRole("option", { name: option }), {
    key: "Enter",
  });
}

function chartRow(runId: string): string {
  const link = within(screen.getByRole("region", { name: "Chart" })).getByRole(
    "link",
    { name: runId },
  );
  expect(link.getAttribute("href")).toBe(`/runs/${runId}`);
  return link.closest("li")?.textContent ?? "";
}

function plotted(container: HTMLElement, kind: "point" | "gap"): string[] {
  return Array.from(container.querySelectorAll("svg[role=img] title"))
    .map((title) => title.textContent ?? "")
    .filter((text) => /^-?\d/.test(text) === (kind === "point"));
}

beforeEach(() => {
  useRunPaneViewStore.setState({ resultsPick: null });
  Object.assign(server, {
    runs: [],
    failing: new Set(),
    detailWorkflow: {},
    holdReads: false,
    held: [],
    started: [],
    peak: 0,
  });
});
afterEach(cleanup);

// Bug: dropping the completed filter shows a newer failed run's output as the result.
test("shows the newest completed run, then an older pick", async () => {
  seedRun("wr_old", 1, { a_output: { note: "older result" } });
  seedRun("wr_new", 2, { a_output: { note: "newer result" } });
  for (const [index, status] of [
    Status.Failed,
    Status.Canceled,
    Status.Running,
  ].entries()) {
    seedRun(
      `wr_${status}`,
      10 + index,
      { a_output: { note: "not a result" } },
      { status },
    );
  }
  renderResults();
  const results = within(screen.getByRole("region", { name: "Results" }));

  expect(await results.findByText("newer result")).toBeTruthy();
  expect(
    results.getByRole("link", { name: "wr_new" }).getAttribute("href"),
  ).toBe("/runs/wr_new");
  const listbox = await openSelect("Completed run");
  expect(within(listbox).getAllByRole("option")).toHaveLength(2);

  fireEvent.keyDown(within(listbox).getByRole("option", { name: /wr_old/ }), {
    key: "Enter",
  });
  expect(await results.findByText("older result")).toBeTruthy();
  expect(results.queryByText("newer result")).toBeNull();
  expect(results.getByRole("link", { name: "wr_old" })).toBeTruthy();
});

// Bug: reading every listed run at once sends up to 20 full run payloads together, or one failed read stops the rest.
test("reads other runs only for a chosen number, two at a time", async () => {
  for (let index = 1; index <= 7; index += 1) {
    seedRun(`wr_${index}`, index, { a_output: { value: index * 10 } });
  }
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient.setQueryData(
    ["workflowRun", "wr_5", "org_a"],
    {
      ...detail(server.runs[4]!),
      status: Status.Running,
      outputs: { a_output: { value: 999 } },
    },
    { updatedAt: Date.now() - 60_000 },
  );
  server.failing.add("wr_4");
  server.holdReads = true;
  const { container } = renderResults({ inspectedRunId: "wr_2", queryClient });

  await waitFor(() => expect(server.started).toEqual(["wr_2", "wr_7"]));
  await release("wr_7");
  await screen.findByText("70");
  expect(server.started).toEqual(["wr_2", "wr_7"]);

  await choose("Number to chart", "a › value");
  expect(chartRow("wr_5")).toContain("Loading");
  while (server.held.length > 0) {
    await release(server.held[server.held.length - 1]!.runId);
  }
  expect(server.peak).toBe(2);
  expect([...server.started].sort()).toEqual(
    [1, 2, 3, 4, 5, 6, 7].map((index) => `wr_${index}`),
  );
  expect(chartRow("wr_4")).toContain("Could not be read");
  expect(plotted(container, "point").map((text) => text.split(" ")[0])).toEqual(
    ["10", "20", "30", "50", "60", "70"],
  );

  server.failing.clear();
  server.holdReads = false;
  fireEvent.click(
    screen.getByRole("button", { name: "Try again to read wr_4" }),
  );
  await waitFor(() => expect(chartRow("wr_4")).toContain("40"));
});

// Bug: a truthiness check or number coercion drops a real zero, or plots a masked, missing or text value as a number.
test("plots recorded numbers by completion time and explains every gap", async () => {
  const truncated = {
    truncated: true,
    reason: "exceeded_max_run_response_value_size",
  };
  seedRun(
    "wr_zero",
    1,
    { a_output: { value: 0 } },
    {
      finished_at: "2026-01-01T11:30:00Z",
    },
  );
  seedRun("wr_four", 2, { a_output: { value: 4 } });
  seedRun("wr_missing", 3, { a_output: { other: 1 } });
  seedRun("wr_text", 4, { a_output: { value: "12" } });
  seedRun("wr_masked", 5, { a_output: { value: "*****" } });
  seedRun("wr_masked_parent", 6, { a_output: "[REDACTED_SECRET]" });
  seedRun("wr_list", 7, { a_output: [{ value: 7 }] });
  seedRun("wr_plain_parent", 7, { a_output: 7 });
  seedRun("wr_large", 8, { a_output: { _truncated: truncated } });
  seedRun("wr_no_time", 9, { a_output: { value: 9 } }, { finished_at: null });
  seedRun("wr_denied", 10, { a_output: { value: 10 } });
  seedRun("wr_newest", 11, {
    a_output: { value: -2.5, list: [1, 2] },
    api_output: { status_code: 200, response_body: { count: 3 } },
    child_output: {
      workflow_run_id: "wr_child",
      outputs: {
        sheet_output: {
          spreadsheet_id: "s",
          sheet_id: 77,
          start_row: 0,
          values: [["1"]],
        },
      },
    },
    extracted_information: [{ value: 5 }],
  });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  server.failing.add("wr_denied");
  const { container } = renderResults({
    inspectedRunId: "wr_four",
    queryClient,
  });

  const listbox = await openSelect("Number to chart");
  expect(
    within(listbox)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["a › value", "api › response_body › count"]);
  fireEvent.keyDown(
    within(listbox).getByRole("option", { name: "a › value" }),
    {
      key: "Enter",
    },
  );

  await waitFor(() => expect(screen.queryByText("Loading…")).toBeNull());
  expect(
    plotted(container, "point").map((text) => text.split(" · ")[2]),
  ).toEqual(["wr_four", "wr_newest", "wr_zero"]);
  expect(plotted(container, "point").map((text) => text.split(" ")[0])).toEqual(
    ["4", "-2.5", "0"],
  );
  expect(plotted(container, "gap")).toHaveLength(8);
  for (const [runId, reason] of [
    ["wr_zero", "0"],
    ["wr_missing", "Not in this run's output"],
    ["wr_text", "Not a number"],
    ["wr_masked", "Redacted"],
    ["wr_masked_parent", "Redacted"],
    ["wr_list", "Not a number"],
    ["wr_plain_parent", "Not a number"],
    ["wr_large", "Too large to show"],
    ["wr_no_time", "No completion time"],
    ["wr_denied", "Could not be read"],
  ] as const) {
    expect(chartRow(runId)).toContain(reason);
  }

  server.failing.add("wr_four");
  await act(() =>
    queryClient.refetchQueries({ queryKey: ["workflowRun", "wr_four"] }),
  );
  await waitFor(() =>
    expect(chartRow("wr_four")).toContain("Could not be read"),
  );
});

// Bug: state or cache not tied to the organization and workflow shows one organization's results in another.
test("clears on an organization switch and hides a run of another workflow", async () => {
  seedRun("wr_a1", 1, { a_output: { value: 111 } });
  seedRun("wr_a2", 2, { a_output: { value: 222 } });
  seedRun(
    "wr_b1",
    1,
    { b_output: { note: "second workflow" } },
    {
      workflow_permanent_id: "wpid_b",
    },
  );
  seedRun(
    "wr_b2",
    2,
    { b_output: { value: 333 } },
    {
      workflow_permanent_id: "wpid_b",
    },
  );
  server.detailWorkflow = { wr_b2: "wpid_other" };
  const { container, switchTo } = renderResults();
  await screen.findByText("222");
  server.holdReads = true;
  await choose("Number to chart", "a › value");
  await waitFor(() => expect(server.held).toHaveLength(1));
  expect(plotted(container, "point")).toHaveLength(1);

  server.holdReads = false;
  switchTo("org_b", "wpid_b");
  expect(container.textContent).not.toMatch(/222|a › value|wr_a/);
  await release("wr_a1");
  expect(await screen.findByText("Couldn't read this run")).toBeTruthy();
  expect(container.textContent).not.toMatch(/111|222|333|a › value|wr_a/);
  expect(container.querySelector("svg[role=img]")).toBeNull();
  await choose("Completed run", /wr_b1/);
  expect(await screen.findByText("second workflow")).toBeTruthy();
});
