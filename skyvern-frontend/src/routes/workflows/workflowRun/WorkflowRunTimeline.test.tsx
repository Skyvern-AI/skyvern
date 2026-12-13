// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { type ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import { Status } from "@/api/types";
import { EXTERNAL_BROWSER_DIAGNOSTIC } from "@/routes/streaming/StreamDiagnostics";
import {
  FakeStreamSocket,
  SCREENCAST_PATH,
  closeVncAndServeFrame,
  expectForcedCdpFrame,
  expectUnforcedInputSocket,
  socketsAt,
  stubAnimationFrame,
} from "@/testUtils/fakeStreamSocket";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineBlockItem as TimelineBlockItem,
  WorkflowRunTimelineItem,
} from "../types/workflowRunTypes";
import type { WorkflowBlock } from "../types/workflowTypes";
import {
  WorkflowRunOverview,
  type WorkflowRunOverviewActiveElement,
} from "./WorkflowRunOverview";
import { WorkflowRunTimeline } from "./WorkflowRunTimeline";
import { DebuggerRunTimeline } from "../debugger/DebuggerRunTimeline";
import { DebuggerRunTimelineMinimal } from "../debugger/DebuggerRunTimelineMinimal";

const mocks = vi.hoisted(() => ({
  workflowRun: undefined as unknown,
  timeline: undefined as unknown,
  statusUnavailable: false,
  timelineQuery: vi.fn(),
  streamTransport: "cdp" as string | undefined,
  isExternal: false,
}));

vi.mock("../hooks/useWorkflowRunQuery", () => ({
  useWorkflowRunQuery: () => ({ data: mocks.workflowRun, isLoading: false }),
}));

vi.mock("../hooks/useWorkflowRunWithWorkflowQuery", () => ({
  useWorkflowRunWithWorkflowQuery: () => ({
    data: mocks.workflowRun,
    isLoading: false,
    isError: mocks.statusUnavailable,
  }),
}));
vi.mock("../hooks/useWorkflowRunTimelineQuery", () => ({
  useWorkflowRunTimelineQuery: (options?: { workflowRunId?: string }) => {
    mocks.timelineQuery(options);
    return { data: mocks.timeline, isLoading: false };
  },
}));
vi.mock("@/hooks/useRuntimeConfig", () => ({
  useStreamTransport: () => ({
    streamTransport: mocks.streamTransport,
    isExternal: mocks.isExternal,
  }),
}));
vi.mock("@/components/BrowserStream", () => ({
  BrowserStream: ({ onClose }: { onClose: () => void }) => (
    <button type="button" data-testid="vnc-stream" onClick={onClose} />
  ),
}));
vi.mock("@/util/env", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/util/env")>()),
  newWssBaseUrl: "ws://127.0.0.1:8000/api/v1",
  getWebSocketProtocols: async () => ["skyvern.v1", "apikey.test"],
}));
vi.mock("@/hooks/useCredentialGetter", () => {
  const credentialGetter = async () => null;
  return { useCredentialGetter: () => credentialGetter };
});
vi.mock("./RunHealChip", () => ({ RunHealChip: () => null }));
vi.mock("./RunReliabilityUplink", () => ({ RunReliabilityUplink: () => null }));
vi.mock("./WorkflowRunBlockScreenshot", () => ({
  WorkflowRunBlockScreenshot: ({ running }: { running: boolean }) => (
    <div data-testid="block-screenshot" data-polling={running} />
  ),
}));
// Radix ScrollArea needs ResizeObserver, which jsdom doesn't provide.
vi.mock("@/components/ui/scroll-area", () => ({
  ScrollArea: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  ScrollAreaViewport: ({ children }: { children?: ReactNode }) => (
    <div>{children}</div>
  ),
}));

// The search Popover + cmdk need ResizeObserver and scrollIntoView, which
// jsdom lacks. Install them for this suite only and restore afterward.
class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const originalScrollIntoView = Element.prototype.scrollIntoView;
let scrollIntoViewMock: ReturnType<typeof vi.fn>;

beforeAll(() => {
  vi.stubGlobal("ResizeObserver", MockResizeObserver);
});

afterAll(() => {
  vi.unstubAllGlobals();
  if (originalScrollIntoView) {
    Element.prototype.scrollIntoView = originalScrollIntoView;
  } else {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});

beforeEach(() => {
  scrollIntoViewMock = vi.fn();
  Element.prototype.scrollIntoView =
    scrollIntoViewMock as unknown as typeof Element.prototype.scrollIntoView;
  // reduced-motion off by default; the jump uses smooth scrolling.
  window.matchMedia = vi
    .fn()
    .mockReturnValue({ matches: false }) as unknown as typeof window.matchMedia;
});

function buildBlock(
  overrides: Partial<WorkflowRunBlock> = {},
): WorkflowRunBlock {
  return {
    workflow_run_block_id: "wrb_default",
    workflow_run_id: "wr_default",
    parent_workflow_run_block_id: null,
    block_type: "http_request",
    label: null,
    description: null,
    title: null,
    status: Status.Completed,
    failure_reason: null,
    output: null,
    continue_on_failure: false,
    task_id: null,
    url: null,
    navigation_goal: null,
    navigation_payload: null,
    data_extraction_goal: null,
    data_schema: null,
    terminate_criterion: null,
    complete_criterion: null,
    include_action_history_in_verification: null,
    engine: null,
    actions: null,
    created_at: "2026-01-01T00:00:00Z",
    modified_at: "2026-01-01T00:00:00Z",
    duration: null,
    loop_values: null,
    current_value: null,
    current_index: null,
    ...overrides,
  };
}

function buildBlockItem(
  block: WorkflowRunBlock,
  children: Array<WorkflowRunTimelineItem> = [],
): TimelineBlockItem {
  return {
    type: "block",
    block,
    children,
    thought: null,
    created_at: block.created_at,
    modified_at: block.modified_at,
  };
}

const noop = () => {};

function renderTimeline(
  activeItem: WorkflowRunOverviewActiveElement,
  options: {
    hideBorder?: boolean;
    hideHeader?: boolean;
    onBlockItemSelected?: (block: WorkflowRunBlock) => void;
  } = {},
) {
  return render(
    <WorkflowRunTimeline
      workflowRunId={undefined}
      activeItem={activeItem}
      hideBorder={options.hideBorder}
      hideHeader={options.hideHeader}
      onLiveStreamSelected={noop}
      onActionItemSelected={noop}
      onBlockItemSelected={options.onBlockItemSelected ?? noop}
      onThoughtItemSelected={noop}
      onIterationSelected={noop}
    />,
  );
}

function expectDomOrder(labels: Array<string>) {
  const nodes = labels.map((label) => screen.getByText(label));
  for (let i = 0; i < nodes.length - 1; i++) {
    expect(
      nodes[i]!.compareDocumentPosition(nodes[i + 1]!) &
        Node.DOCUMENT_POSITION_FOLLOWING,
      `expected "${labels[i]}" to render before "${labels[i + 1]}"`,
    ).toBeTruthy();
  }
}

afterEach(() => {
  // Restore before the setup file's afterEach awaits a real macrotask; a
  // failed assertion mid-test would otherwise leave fake timers installed
  // and hang that hook.
  vi.useRealTimers();
  cleanup();
  mocks.workflowRun = undefined;
  mocks.timeline = undefined;
  mocks.statusUnavailable = false;
  mocks.timelineQuery.mockClear();
  mocks.streamTransport = "cdp";
  mocks.isExternal = false;
});

describe("WorkflowRunTimeline", () => {
  it("opens the selected attempt and preserves manual expansion across retries", () => {
    const workflowRun = {
      workflow_run_id: "wr_default",
      status: Status.Running,
      attempt: 2,
      workflow: { workflow_definition: { blocks: [] } },
    };
    const historicalBlock = buildBlock({
      workflow_run_block_id: "wrb_historical",
      label: "historical_block",
    });
    mocks.workflowRun = workflowRun;
    const timeline = [{ ...buildBlockItem(historicalBlock), attempt: 1 }];
    mocks.timeline = timeline;
    const view = (activeItem: WorkflowRunOverviewActiveElement) => (
      <WorkflowRunTimeline
        workflowRunId="wr_default"
        activeItem={activeItem}
        onLiveStreamSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
        onThoughtItemSelected={noop}
        onIterationSelected={noop}
      />
    );
    const { rerender } = render(view(historicalBlock));
    const historicalGroup = () =>
      screen.getByRole("button", { name: /Attempt 1$/ });
    expect(historicalGroup().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("historical_block").closest("[hidden]")).toBeNull();
    expect(
      screen
        .getByRole("button", { name: /Attempt 2/ })
        .getAttribute("aria-expanded"),
    ).toBe("true");

    mocks.workflowRun = { ...workflowRun, attempt: 3 };
    mocks.timeline = [
      ...timeline,
      {
        ...buildBlockItem(buildBlock({ workflow_run_block_id: "wrb_current" })),
        attempt: 3,
      },
    ];
    rerender(view({ ...historicalBlock }));
    expect(historicalGroup().getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(historicalGroup());
    rerender(view({ ...historicalBlock }));
    expect(historicalGroup().getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText("historical_block")).toBeNull();

    fireEvent.click(historicalGroup());
    rerender(view(null));
    mocks.workflowRun = { ...workflowRun, attempt: 4 };
    rerender(view(null));
    expect(historicalGroup().getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText("historical_block").closest("[hidden]")).toBeNull();
    expect(
      screen
        .getByRole("button", { name: /Attempt 3$/ })
        .getAttribute("aria-expanded"),
    ).toBe("false");
    expect(
      screen
        .getByRole("button", { name: /Attempt 4/ })
        .getAttribute("aria-expanded"),
    ).toBe("true");
  });

  it("restarts block numbering in each attempt", () => {
    mocks.workflowRun = {
      workflow_run_id: "wr_default",
      status: Status.Completed,
      attempt: 2,
      workflow: { workflow_definition: { blocks: [] } },
    };
    mocks.timeline = [1, 2].map((attempt) => ({
      ...buildBlockItem(
        buildBlock({
          workflow_run_block_id: `wrb_attempt_${attempt}`,
          label: `attempt_${attempt}_block`,
          created_at: `2026-01-01T00:0${attempt}:00Z`,
        }),
      ),
      attempt,
    }));

    renderTimeline(null);
    fireEvent.click(screen.getByRole("button", { name: /Attempt 1$/ }));

    for (const attempt of [1, 2]) {
      const row = screen
        .getByText(`attempt_${attempt}_block`)
        .closest("button")!;
      expect(within(row).getByText("#1")).toBeDefined();
    }
  });

  it("hides the Live control during a retry wait and restores it for the next attempt", () => {
    const workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Failed,
      attempt: 1,
      retry_pending: true,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.workflowRun = workflowRun;
    mocks.timeline = [];
    const view = () => (
      <WorkflowRunTimeline
        workflowRunId="wr_1"
        activeItem={null}
        onLiveStreamSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
        onThoughtItemSelected={noop}
        onIterationSelected={noop}
      />
    );
    const { rerender } = render(view());
    const liveControl = {
      name: "Jump to the live stream of the running workflow",
    };
    expect(screen.queryByRole("button", liveControl)).toBeNull();

    mocks.workflowRun = {
      ...workflowRun,
      status: Status.Running,
      attempt: 2,
      retry_pending: false,
    };
    rerender(view());
    expect(screen.getByRole("button", liveControl)).toBeDefined();
  });

  it("stops overview artifact polling during a retry delay and resumes for the next attempt", () => {
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Failed,
      retry_pending: true,
    };
    mocks.timeline = [buildBlockItem(buildBlock())];
    const client = new QueryClient();
    const view = () => (
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/?active=wrb_default"]}>
          <WorkflowRunOverview />
        </MemoryRouter>
      </QueryClientProvider>
    );
    const { rerender } = render(view());

    expect(screen.getByTestId("block-screenshot").dataset.polling).toBe(
      "false",
    );

    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Running,
      attempt: 2,
    };
    rerender(view());
    expect(screen.getByTestId("block-screenshot").dataset.polling).toBe("true");
    client.clear();
  });

  it("does not offer a live stream from an unavailable status payload", () => {
    mocks.workflowRun = {
      status: Status.Running,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: { workflow_definition: { finally_block_label: null } },
    };
    mocks.timeline = [];
    mocks.statusUnavailable = true;

    renderTimeline(null);
    expect(
      screen.queryByRole("button", {
        name: "Jump to the live stream of the running workflow",
      }),
    ).toBeNull();
  });

  it("renders blocks in global execution order, not branch-tree order", () => {
    // Regression: block_8/block_12 are branch children of conditional
    // block_2 but executed after root loop block_5. The tree rendering used
    // to print them above the loop, implying the run continued past the
    // terminated block.
    const conditional = buildBlock({
      workflow_run_block_id: "wrb_block_2",
      block_type: "conditional",
      label: "block_2",
      created_at: "2026-06-10T07:16:29Z",
    });
    const loop = buildBlock({
      workflow_run_block_id: "wrb_block_5",
      block_type: "for_loop",
      label: "block_5",
      loop_values: ["account_1"],
      created_at: "2026-06-10T07:19:06Z",
    });
    const loopChild = buildBlock({
      workflow_run_block_id: "wrb_goto_viewbill",
      block_type: "navigation",
      label: "goto_viewbill",
      parent_workflow_run_block_id: "wrb_block_5",
      created_at: "2026-06-10T07:19:11Z",
      current_index: 0,
    });
    const branchConditional = buildBlock({
      workflow_run_block_id: "wrb_block_8",
      block_type: "conditional",
      label: "block_8",
      parent_workflow_run_block_id: "wrb_block_2",
      created_at: "2026-06-10T07:29:32Z",
    });
    const terminated = buildBlock({
      workflow_run_block_id: "wrb_block_12",
      block_type: "navigation",
      label: "block_12",
      status: Status.Terminated,
      parent_workflow_run_block_id: "wrb_block_8",
      created_at: "2026-06-10T07:39:31Z",
    });

    mocks.workflowRun = {
      status: Status.Terminated,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.timeline = [
      buildBlockItem(conditional, [
        buildBlockItem(branchConditional, [buildBlockItem(terminated)]),
      ]),
      buildBlockItem(loop, [buildBlockItem(loopChild)]),
    ];

    // Selecting the loop child keeps the loop and its iteration expanded so
    // the nested row is visible for the ordering assertion.
    renderTimeline(loopChild);

    expectDomOrder([
      "block_2",
      "block_5",
      "goto_viewbill",
      "block_8",
      "block_12",
    ]);
  });

  it("renders the terminated block as the last row", () => {
    const conditional = buildBlock({
      workflow_run_block_id: "wrb_cond",
      block_type: "conditional",
      label: "branch_check",
      created_at: "2026-06-10T07:16:29Z",
    });
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop",
      block_type: "for_loop",
      label: "download_loop",
      created_at: "2026-06-10T07:19:06Z",
    });
    const terminated = buildBlock({
      workflow_run_block_id: "wrb_terminated",
      block_type: "navigation",
      label: "final_navigation",
      status: Status.Terminated,
      parent_workflow_run_block_id: "wrb_cond",
      created_at: "2026-06-10T07:39:31Z",
    });

    mocks.workflowRun = {
      status: Status.Terminated,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.timeline = [
      buildBlockItem(conditional, [buildBlockItem(terminated)]),
      buildBlockItem(loop),
    ];

    renderTimeline(null);

    expectDomOrder(["branch_check", "download_loop", "final_navigation"]);
  });

  it("folds a not-taken branch into one collapsed row and greys unreached blocks", () => {
    const conditional = buildBlock({
      workflow_run_block_id: "wrb_cond",
      block_type: "conditional",
      label: "branch_check",
      created_at: "2026-06-10T07:16:29Z",
      output: {
        evaluations: [
          {
            branch_id: "br_taken",
            branch_index: 0,
            criteria_type: "jinja2_template",
            original_expression: "{{ found }}",
            rendered_expression: "true",
            result: true,
            is_matched: true,
            is_default: false,
            next_block_label: "block_8",
            error: null,
          },
          {
            branch_id: "br_other",
            branch_index: 1,
            criteria_type: "jinja2_template",
            original_expression: "{{ needs_other_path }}",
            rendered_expression: "false",
            result: false,
            is_matched: false,
            is_default: false,
            next_block_label: "other_path",
            error: null,
          },
        ],
      } as WorkflowRunBlock["output"],
    });
    const takenChild = buildBlock({
      workflow_run_block_id: "wrb_block_8",
      block_type: "navigation",
      label: "block_8",
      status: Status.Terminated,
      parent_workflow_run_block_id: "wrb_cond",
      created_at: "2026-06-10T07:29:32Z",
    });

    mocks.workflowRun = {
      status: Status.Terminated,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: {
          finally_block_label: null,
          blocks: [
            {
              block_type: "conditional",
              label: "branch_check",
              branch_conditions: [
                {
                  id: "br_taken",
                  next_block_label: "block_8",
                  is_default: false,
                },
                {
                  id: "br_other",
                  description: "Use alternate path",
                  criteria: {
                    description: "Alternate path needed",
                  },
                  next_block_label: "other_path",
                  is_default: false,
                },
              ],
            },
            {
              block_type: "navigation",
              label: "block_8",
              next_block_label: "tail_block",
            },
            { block_type: "navigation", label: "other_path" },
            { block_type: "navigation", label: "tail_block" },
          ] as unknown as Array<WorkflowBlock>,
        },
      },
    };
    mocks.timeline = [
      buildBlockItem(conditional, [buildBlockItem(takenChild)]),
    ];

    renderTimeline(null);

    expect(screen.queryByText("· Use alternate path")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    expect(screen.getAllByText("block_8")).toHaveLength(1);
    expect(screen.queryByText("other_path")).toBeNull();
    expect(screen.getByText("· Use alternate path")).toBeDefined();
    expect(screen.getByText("condition false")).toBeDefined();
    expect(screen.getByText("1 block")).toBeDefined();
    expect(
      screen
        .getByText("Didn't run: the run ended before reaching this block")
        .closest("div.min-w-0")?.textContent,
    ).toContain("tail_block");

    fireEvent.click(
      screen.getByRole("button", { name: "Expand skipped branch" }),
    );
    expect(
      screen
        .getByText("Didn't run: its conditional branch was not taken")
        .closest("div.min-w-0")?.textContent,
    ).toContain("other_path");
    expectDomOrder([
      "branch_check",
      "B • Else If",
      "other_path",
      "block_8",
      "tail_block",
    ]);
  });
});

describe("timeline header counts", () => {
  function seed(totalSteps = 0, actions: WorkflowRunBlock["actions"] = null) {
    mocks.workflowRun = {
      status: Status.Completed,
      total_steps: totalSteps,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.timeline = [
      buildBlockItem(
        buildBlock({ workflow_run_block_id: "wrb_a", label: "A", actions }),
      ),
    ];
  }

  // The header reports executed timeline blocks, not task steps.
  it("omits the steps chip when the run reports no steps", () => {
    seed();

    renderTimeline(null);

    const { container } = renderTimeline(null);

    expect(container.textContent).not.toContain("steps");
  });

  it("shows the executed block count instead of a steps chip", () => {
    seed(3, [{ action_id: "act_1" }] as unknown as WorkflowRunBlock["actions"]);

    const { container } = renderTimeline(null);

    expect(container.textContent).toContain("1 block");
    expect(container.textContent).toContain("1 action");
    expect(container.textContent).not.toContain("steps");
    // No configured blocks means no completed/configured ratio to explain, so
    // the metric stays plain text rather than an empty focus stop.
    const blockMetric = Array.from(container.querySelectorAll("span")).find(
      (el) => el.textContent === "1 block",
    );
    expect(blockMetric?.getAttribute("tabindex")).toBeNull();
  });
});

// The studio pane already paints this exact surface, so the card would draw a
// box inside its own fill; the legacy run view sits in a sidebar column on the
// page background, where the border is the only thing separating it. The two
// callers must stay divergent — collapsing them regresses one page or the other.
describe("timeline surface", () => {
  const CARD_CLASSES = ["border", "border-border", "bg-slate-elevation1"];

  function seed() {
    mocks.workflowRun = {
      status: Status.Completed,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.timeline = [
      buildBlockItem(
        buildBlock({ workflow_run_block_id: "wrb_a", label: "A" }),
      ),
    ];
  }

  function timelineRoot(container: HTMLElement) {
    return container.firstElementChild as HTMLElement;
  }

  it("drops the card border and fill when hideBorder is set (studio)", () => {
    seed();
    const { container } = renderTimeline(null, { hideBorder: true });
    const root = timelineRoot(container);
    for (const cls of CARD_CLASSES) {
      expect(root.classList.contains(cls)).toBe(false);
    }
  });

  it("renders only the list when hideHeader is set", () => {
    seed();
    const { container } = renderTimeline(null, { hideHeader: true });
    const scope = within(container);
    expect(scope.queryByText("Timeline")).toBeNull();
    expect(
      scope.queryByText(
        (_, node) =>
          node?.tagName === "SPAN" &&
          /^\d+ blocks?$/.test(node.textContent ?? ""),
      ),
    ).toBeNull();
    expect(scope.queryByText(/credits$/)).toBeNull();
  });

  it("keeps the card border and fill when hideBorder is omitted (legacy parity)", () => {
    seed();
    const { container } = renderTimeline(null);
    const root = timelineRoot(container);
    for (const cls of CARD_CLASSES) {
      expect(root.classList.contains(cls)).toBe(true);
    }
  });
});

// The selection can land on a nested row from outside the timeline — the editor
// canvas pin, a deep link — so the reveal + scroll must not depend on the row
// being clickable (a collapsed ancestor unmounts it entirely).
describe("timeline selection reveal", () => {
  const child1 = buildBlock({
    workflow_run_block_id: "wrb_child_1",
    block_type: "navigation",
    label: "census_hold",
    parent_workflow_run_block_id: "wrb_container",
    created_at: "2026-01-01T00:00:10Z",
  });
  const child2 = buildBlock({
    workflow_run_block_id: "wrb_child_2",
    block_type: "navigation",
    label: "submit_form",
    parent_workflow_run_block_id: "wrb_container",
    created_at: "2026-01-01T00:00:20Z",
  });

  function seed() {
    mocks.workflowRun = {
      status: Status.Completed,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_container",
          block_type: "task_v2",
          label: "container",
          created_at: "2026-01-01T00:00:00Z",
        }),
        [buildBlockItem(child1), buildBlockItem(child2)],
      ),
    ];
  }

  it("reveals and scrolls a nested row when the selection lands on it from outside", () => {
    vi.useFakeTimers();
    seed();

    const { rerender } = renderTimeline(null);
    // The container starts collapsed; the nested row is not mounted at all.
    expect(screen.queryByText("census_hold")).toBeNull();

    rerender(
      <WorkflowRunTimeline
        workflowRunId={undefined}
        activeItem={child1}
        onLiveStreamSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
        onThoughtItemSelected={noop}
        onIterationSelected={noop}
      />,
    );

    expect(screen.getByText("census_hold")).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(300);
    });
    const scrolled = scrollIntoViewMock.mock.contexts[0] as HTMLElement;
    expect(scrolled.textContent).toContain("census_hold");
  });

  it("a new selection into a container reopens it after a manual collapse", () => {
    vi.useFakeTimers();
    seed();

    const view = renderTimeline(child1);
    expect(screen.getByText("census_hold")).toBeTruthy();

    // The user hides the container; their choice holds for the CURRENT selection.
    fireEvent.click(screen.getByRole("button", { name: "Collapse" }));
    expect(screen.queryByText("census_hold")).toBeNull();

    // A different nested selection outranks the old collapse.
    view.rerender(
      <WorkflowRunTimeline
        workflowRunId={undefined}
        activeItem={child2}
        onLiveStreamSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
        onThoughtItemSelected={noop}
        onIterationSelected={noop}
      />,
    );

    expect(screen.getByText("submit_form")).toBeTruthy();
  });
});

describe("timeline auto-reveal", () => {
  function timelineElement(stoppedBlockId: string | null = null) {
    return (
      <WorkflowRunTimeline
        workflowRunId={undefined}
        activeItem={null}
        revealActiveItem={false}
        stoppedBlockId={stoppedBlockId}
        onLiveStreamSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
        onThoughtItemSelected={noop}
        onIterationSelected={noop}
      />
    );
  }

  function seedRun(status: Status) {
    mocks.workflowRun = {
      status,
      total_steps: 0,
      credits_used: 0,
      cached_credits_used: 0,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  const finishedBlock = buildBlockItem(
    buildBlock({
      workflow_run_block_id: "wrb_portal",
      block_type: "for_loop",
      label: "earlier_loop",
      loop_values: ["a"],
      created_at: "2026-01-01T00:00:00Z",
    }),
    [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_portal_child",
          label: "earlier_child",
          current_index: 0,
          created_at: "2026-01-01T00:00:01Z",
        }),
      ),
    ],
  );

  // outer loop > iteration > inner loop > iteration > leaf
  function nestedRun(
    leafStatus: Status,
    loopStatus: Status,
    leafIteration: number,
  ): WorkflowRunTimelineItem {
    const leaf = buildBlock({
      workflow_run_block_id: `wrb_leaf_${leafIteration}`,
      label: `leaf_${leafIteration}`,
      status: leafStatus,
      current_index: leafIteration,
      created_at: `2026-01-01T00:00:1${leafIteration}Z`,
    });
    const doneLeaf = buildBlock({
      workflow_run_block_id: "wrb_leaf_done",
      label: "leaf_done",
      current_index: 0,
      created_at: "2026-01-01T00:00:05Z",
    });
    const inner = buildBlock({
      workflow_run_block_id: "wrb_inner",
      block_type: "for_loop",
      label: "inner_loop",
      status: loopStatus,
      loop_values: ["x", "y", "z"],
      current_index: 1,
      created_at: "2026-01-01T00:00:04Z",
    });
    const siblingIteration = buildBlock({
      workflow_run_block_id: "wrb_sibling",
      label: "sibling_iteration_child",
      current_index: 0,
      created_at: "2026-01-01T00:00:03Z",
    });
    return buildBlockItem(
      buildBlock({
        workflow_run_block_id: "wrb_outer",
        block_type: "for_loop",
        label: "outer_loop",
        status: loopStatus,
        loop_values: ["p", "q"],
        created_at: "2026-01-01T00:00:02Z",
      }),
      [
        buildBlockItem(siblingIteration),
        buildBlockItem(inner, [buildBlockItem(doneLeaf), buildBlockItem(leaf)]),
      ],
    );
  }

  it("keeps every row closed while the run is still going", () => {
    seedRun(Status.Running);
    mocks.timeline = [
      finishedBlock,
      nestedRun(Status.Running, Status.Running, 1),
    ];

    const view = render(timelineElement());

    expect(screen.queryByText("leaf_1")).toBeNull();
    expect(screen.queryByText("earlier_child")).toBeNull();
    expect(screen.queryByText("sibling_iteration_child")).toBeNull();
    expect(screen.queryByText("leaf_done")).toBeNull();

    mocks.timeline = [
      finishedBlock,
      nestedRun(Status.Running, Status.Running, 2),
    ];
    view.rerender(timelineElement());
    expect(screen.queryByText("leaf_2")).toBeNull();
  });

  it("keeps a manual expand while the run continues", () => {
    seedRun(Status.Running);
    mocks.timeline = [nestedRun(Status.Running, Status.Running, 1)];

    const view = render(timelineElement());
    fireEvent.click(screen.getAllByRole("button", { name: "Expand" })[0]!);
    expect(screen.getByText("Iteration 2")).toBeTruthy();

    mocks.timeline = [nestedRun(Status.Running, Status.Running, 2)];
    view.rerender(timelineElement());
    expect(screen.getByText("Iteration 2")).toBeTruthy();
  });

  it("shows a failure three loops deep on load", () => {
    seedRun(Status.Failed);
    const leaf = buildBlock({
      workflow_run_block_id: "wrb_fail_leaf",
      label: "download_invoice",
      status: Status.Failed,
      current_index: 2,
      created_at: "2026-01-01T00:00:30Z",
    });
    const loop = (
      id: string,
      index: number | null,
      child: WorkflowRunTimelineItem,
    ) =>
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: id,
          block_type: "for_loop",
          label: id,
          status: Status.Failed,
          loop_values: ["1", "2", "3"],
          current_index: index,
          created_at: "2026-01-01T00:00:20Z",
        }),
        [child],
      );
    mocks.timeline = [
      finishedBlock,
      loop(
        "loop_a",
        null,
        loop("loop_b", 1, loop("loop_c", 0, buildBlockItem(leaf))),
      ),
    ];

    render(timelineElement("wrb_fail_leaf"));

    expect(screen.getByText("download_invoice")).toBeTruthy();
    expect(screen.queryByText("earlier_child")).toBeNull();
  });
});

describe("timeline run resolution", () => {
  it("states no run rather than deferring to the route when the prop is undefined", () => {
    renderTimeline(null);

    expect(mocks.timelineQuery).toHaveBeenCalledWith({
      workflowRunId: undefined,
    });
  });

  it("scopes the timeline to an explicit run id prop", () => {
    render(
      <WorkflowRunTimeline
        activeItem={null}
        workflowRunId="wr_explicit"
        onLiveStreamSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
        onThoughtItemSelected={noop}
        onIterationSelected={noop}
      />,
    );

    expect(mocks.timelineQuery).toHaveBeenCalledWith({
      workflowRunId: "wr_explicit",
    });
  });
});

it("shows debugger execution indicators only between retry waits in both timeline variants", () => {
  const run: { status: Status; retry_pending: boolean; attempt: number } = {
    status: Status.Running,
    retry_pending: false,
    attempt: 1,
  };
  mocks.workflowRun = run;
  mocks.timeline = [];
  const view = () => (
    <>
      <DebuggerRunTimeline
        activeItem={null}
        onObserverThoughtCardSelected={noop}
        onActionItemSelected={noop}
        onBlockItemSelected={noop}
      />
      <DebuggerRunTimelineMinimal />
    </>
  );
  const { container, rerender } = render(view());
  expect(screen.getAllByText(/formulating actions/i)).toHaveLength(2);
  expect(container.querySelector(".animate-pulse")).not.toBeNull();

  run.status = Status.Failed;
  run.retry_pending = true;
  rerender(view());
  expect(screen.queryAllByText(/formulating actions/i)).toHaveLength(0);
  expect(screen.getByText("Workflow timeline is empty")).toBeTruthy();
  expect(screen.getByText("-")).toBeTruthy();
  expect(container.querySelector(".animate-pulse")).toBeNull();

  mocks.timeline = [buildBlockItem(buildBlock({ label: "finished_attempt" }))];
  rerender(view());
  expect(screen.getByText("finished_attempt")).toBeTruthy();
  expect(container.querySelector(".animate-pulse")).toBeNull();

  run.status = Status.Running;
  run.retry_pending = false;
  run.attempt = 2;
  rerender(view());
  expect(screen.getAllByText(/formulating actions/i)).toHaveLength(2);
  expect(screen.queryByText("finished_attempt")).toBeNull();
  mocks.timeline = [{ ...buildBlockItem(buildBlock()), attempt: 2 }];
  rerender(view());
  expect(screen.queryAllByText(/formulating actions/i)).toHaveLength(0);
  expect(container.querySelectorAll(".animate-pulse")).toHaveLength(2);
});

it.each([1, 2])(
  "does not formulate actions during attempt %s's retry wait",
  (attempt) => {
    mocks.workflowRun = {
      workflow_run_id: "wr_empty",
      status: Status.Failed,
      retry_pending: true,
      attempt,
    };
    mocks.timeline = [];
    renderTimeline(null);
    expect(screen.queryByText("Formulating actions...")).toBeNull();
  },
);

it.each([
  ["user_code_error", "The block's code raised an error"],
  ["E_CUSTOM", "E_CUSTOM"],
])("labels attempt errors for %s", (code, label) => {
  mocks.workflowRun = {
    workflow_run_id: "wr_errors",
    status: Status.Failed,
    attempt: 2,
    attempts: [
      { attempt_number: 1, status: Status.Failed, error_codes: [code] },
    ],
  };
  mocks.timeline = [];
  renderTimeline(null);
  expect(
    screen.getByRole("button", {
      name: new RegExp(`Attempt 1.*failed.*${label}`),
    }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: /Attempt 2.*failed/ }),
  ).toBeTruthy();
});

describe("WorkflowRunOverview CDP fallback after a VNC close", () => {
  const SESSION = "pbs_overview";
  let client: QueryClient;

  function renderOverview(status: Status = Status.Running) {
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status,
      browser_session_id: SESSION,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    mocks.timeline = [];
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <WorkflowRunOverview />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  beforeEach(() => {
    client = new QueryClient();
    mocks.streamTransport = "vnc";
    stubAnimationFrame();
    vi.stubGlobal("WebSocket", FakeStreamSocket);
  });

  afterEach(() => {
    cleanup();
    client.clear();
    FakeStreamSocket.instances.length = 0;
    vi.unstubAllGlobals();
    vi.stubGlobal("ResizeObserver", MockResizeObserver);
  });

  it("renders a frame from a force_cdp screencast instead of the 4001 panel", async () => {
    renderOverview();
    expect(socketsAt(SCREENCAST_PATH)).toHaveLength(0);
    const socket = await closeVncAndServeFrame("frame-1");
    await expectForcedCdpFrame(socket, SESSION, "frame-1");
  });

  it("keeps the paused run's input socket on its own unforced path", async () => {
    renderOverview(Status.Paused);
    const socket = await closeVncAndServeFrame("frame-2");
    await expectForcedCdpFrame(socket, SESSION, "frame-2");
    expectUnforcedInputSocket(SESSION);
  });

  it("opens the screencast without force_cdp on the cdp transport", async () => {
    mocks.streamTransport = "cdp";
    renderOverview();
    expect(screen.queryByTestId("vnc-stream")).toBeNull();
    await waitFor(() => expect(socketsAt(SCREENCAST_PATH)).toHaveLength(1));
    expect(new URL(socketsAt(SCREENCAST_PATH)[0]!.url).search).toBe("");
  });

  it("opens no socket for an external browser", async () => {
    mocks.isExternal = true;
    renderOverview();
    await act(async () => {});
    expect(FakeStreamSocket.instances).toHaveLength(0);
    expect(screen.getByText(EXTERNAL_BROWSER_DIAGNOSTIC.title)).toBeTruthy();
  });

  it("stays on VNC with no screencast socket until VNC closes", async () => {
    renderOverview();
    await act(async () => {});
    expect(screen.getByTestId("vnc-stream")).toBeTruthy();
    expect(socketsAt(SCREENCAST_PATH)).toHaveLength(0);
  });
});
