// @vitest-environment jsdom

import { StudioPaneDefaultsProvider } from "../StudioPaneDefaults";
import { useStudioPanes } from "../useStudioPanes";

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
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useSearchParams,
} from "react-router-dom";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  onTestFinished,
  test,
  vi,
} from "vitest";
import { type ReactNode } from "react";

import {
  ActionTypes,
  Status,
  type ActionsApiResponse,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { WorkflowPermanentIdContext } from "@/routes/workflows/WorkflowPermanentIdContext";
import { PageSlotsProvider, type PageSlots } from "@/store/PageSlots";
import { useRunPaneViewStore } from "@/store/useRunPaneViewStore";
import { useRunViewStore } from "@/store/RunViewStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { useWorkflowBlockSearchStore } from "@/store/WorkflowBlockSearchStore";
import { useWorkflowPanelStore } from "@/store/WorkflowPanelStore";
import { useWorkflowPresentationStore } from "@/store/WorkflowPresentationStore";
import { useWorkflowYamlEditorStore } from "@/store/WorkflowYamlEditorStore";
import { useLocateBlockStore } from "../../editor/runValidation/useLocateBlockStore";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import { EmberChat } from "../../ember/EmberChat";
import { StudioPaneCompactContext } from "../StudioShellContext";
import { RunPaneViewToggles } from "./RunPaneHeader";
import { type RunErrorCode } from "../runProjections";
import { RunFailureLine } from "./RunFailurePresentation";
import capturedRun from "../__fixtures__/completed-code-block-run.json";
import { RunView } from "./RunView";

const mocks = vi.hoisted(() => ({
  workflowRun: undefined as unknown,
  timeline: undefined as unknown,
  onboarding: null as null | {
    recoveryGuidanceAssignment: {
      organization_id: string;
      experiment_version: string;
      arm: "control" | "treatment";
      eligible_run_id: string;
    } | null;
  },
  recoverySurfaceEnabled: false,
  isPlaceholderData: false,
  statusUnavailable: false,
  runStatusFetched: true,
  refetchRunStatus: vi.fn(),
  refreshOnboarding: vi.fn(),
  posthogCapture: vi.fn(),
}));
const { getSpy } = vi.hoisted(() => ({ getSpy: vi.fn() }));

vi.mock("@/api/AxiosClient", () => ({
  getClient: async () => ({ get: getSpy }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => undefined,
}));

vi.mock("../../hooks/useWorkflowRunWithWorkflowQuery", () => ({
  useWorkflowRunWithWorkflowQuery: () => ({
    data: mocks.workflowRun,
    isLoading: false,
    isPlaceholderData: mocks.isPlaceholderData,
    isError: mocks.statusUnavailable,
    isFetchedAfterMount: mocks.runStatusFetched,
    refetch: mocks.refetchRunStatus,
  }),
}));
vi.mock("../../hooks/useWorkflowRunTimelineQuery", () => ({
  useWorkflowRunTimelineQuery: () => ({
    data: mocks.timeline,
    isLoading: false,
    isPlaceholderData: mocks.isPlaceholderData,
  }),
}));
vi.mock("../../hooks/useRefreshOnboardingOnRunCompletion", () => ({
  useRefreshOnboardingOnRunCompletion: (run: unknown) =>
    mocks.refreshOnboarding(run),
}));
vi.mock("@/store/onboarding/useOnboardingState", () => ({
  useOnboardingStateOptional: () => mocks.onboarding,
}));
vi.mock("@/hooks/useFeatureFlag", () => ({
  useFeatureFlag: () => mocks.recoverySurfaceEnabled,
}));
vi.mock("../../workflowRun/WorkflowRunVerificationCodeForm", () => ({
  WorkflowRunVerificationCodeForm: () => null,
}));
// Radix ScrollArea needs ResizeObserver, which jsdom doesn't provide.
vi.mock("@/components/ui/scroll-area", () => ({
  ScrollArea: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  ScrollAreaViewport: ({ children }: { children?: ReactNode }) => (
    <div>{children}</div>
  ),
}));
// The header's "…" menu (Radix DropdownMenu) scrolls its focused item into
// view on open; jsdom implements neither that nor ResizeObserver.
Element.prototype.scrollIntoView = () => {};
Element.prototype.scrollTo = () => {};
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}
vi.mock("posthog-js/react", () => ({
  useFeatureFlagEnabled: () => false,
  usePostHog: () => ({ capture: vi.fn() }),
}));
vi.mock("posthog-js", () => ({
  default: { capture: (...args: unknown[]) => mocks.posthogCapture(...args) },
}));
// The header toggles resolve the inspected run themselves; pin it to the same
// run the RunView under test renders (avoids the latest-run fallback query).
vi.mock("../useStudioInspectedRun", () => ({
  useStudioInspectedRun: () => ({
    runId: "wr_1",
    explicit: true,
    pending: false,
  }),
}));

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
): WorkflowRunTimelineItem {
  return {
    type: "block",
    block,
    children,
    thought: null,
    created_at: block.created_at,
    modified_at: block.modified_at,
  };
}

function buildAction(
  overrides: Partial<ActionsApiResponse> = {},
): ActionsApiResponse {
  return {
    action_id: "act_default",
    action_type: ActionTypes.Click,
    status: Status.Completed,
    intention: null,
    description: null,
    reasoning: null,
    step_id: "step_default",
    action_order: 0,
    screenshot_artifact_id: null,
    ...overrides,
  } as ActionsApiResponse;
}

function seedForLoopRun() {
  // current_index 0 keeps the header's fallback chip on "Iteration 1" so the
  // timeline's "Iteration 2" row is the only "Iteration 2" before selection.
  const loop = buildBlock({
    workflow_run_block_id: "wrb_loop",
    block_type: "for_loop",
    label: "checkout-loop",
    loop_values: ["alpha", "beta"],
    current_index: 0,
    current_value: "alpha",
    created_at: "2026-06-10T00:00:00Z",
    modified_at: "2026-06-10T00:01:00Z",
  });
  const iter0 = buildBlock({
    workflow_run_block_id: "wrb_iter0",
    block_type: "task",
    label: "iter0-task",
    parent_workflow_run_block_id: "wrb_loop",
    current_index: 0,
    created_at: "2026-06-10T00:00:10Z",
  });
  const iter1 = buildBlock({
    workflow_run_block_id: "wrb_iter1",
    block_type: "task",
    label: "iter1-task",
    parent_workflow_run_block_id: "wrb_loop",
    current_index: 1,
    created_at: "2026-06-10T00:00:20Z",
  });
  mocks.timeline = [
    buildBlockItem(loop, [buildBlockItem(iter0), buildBlockItem(iter1)]),
  ];
  mocks.workflowRun = {
    workflow_run_id: "wr_1",
    status: Status.Completed,
    workflow: {
      workflow_definition: { blocks: [], finally_block_label: null },
    },
  };
}

function seedCompletedRun(overrides: Record<string, unknown> = {}) {
  mocks.timeline = [];
  mocks.workflowRun = {
    workflow_run_id: "wr_1",
    status: Status.Completed,
    downloaded_file_urls: [],
    downloaded_files: [],
    errors: null,
    outputs: null,
    workflow: {
      workflow_definition: { blocks: [], finally_block_label: null },
    },
    ...overrides,
  };
}

function sealedSavedRunReplayOverrides(): Record<string, unknown> {
  const runId = process.env.SAVED_RUN_REPLAY_RUN_ID;
  if (runId === undefined) {
    return {};
  }
  expect(runId).toBe("wr_568303252034165152");
  expect(process.env.SAVED_RUN_REPLAY_TERMINAL_STATUS).toBe(Status.Completed);
  expect(process.env.SAVED_RUN_REPLAY_BLOCK_OUTPUT).toBe("null");
  expect(process.env.SAVED_RUN_REPLAY_MISSING_FIELD).toBe(
    "workflow_run_block_output",
  );
  return {
    workflow_run_id: runId,
    status: process.env.SAVED_RUN_REPLAY_TERMINAL_STATUS,
    outputs: null,
  };
}

function seedRunningRun() {
  mocks.timeline = [
    buildBlockItem(
      buildBlock({
        workflow_run_block_id: "wrb_1",
        label: "goto-block",
        actions: [
          buildAction({
            action_id: "act_1",
            action_order: 0,
            screenshot_artifact_id: "art_1",
          }),
        ],
      }),
    ),
  ];
  mocks.workflowRun = {
    workflow_run_id: "wr_1",
    status: Status.Running,
    browser_session_id: "pbs_1",
    workflow: {
      workflow_definition: { blocks: [], finally_block_label: null },
    },
  };
}

function LocationSpy() {
  const { panes } = useStudioPanes();
  const location = useLocation();
  return (
    <>
      <output data-testid="runtime-panes">{panes.join(",")}</output>
      <div data-testid="location-pathname">{location.pathname}</div>
      <div data-testid="location-search">{location.search}</div>
      <div data-testid="location-state">{JSON.stringify(location.state)}</div>
    </>
  );
}

// Stands in for the editor canvas: selecting a block there mirrors the label
// into ?selected-block= (useSelectedBlockUrlSync).
function SelectBlockOnCanvas({ label }: { label: string }) {
  const [params, setParams] = useSearchParams();
  return (
    <button
      onClick={() => {
        const next = new URLSearchParams(params);
        next.set("selected-block", label);
        setParams(next, { replace: true });
      }}
    >
      canvas: select {label}
    </button>
  );
}

function ReleaseEmberRunFocus() {
  const [params, setParams] = useSearchParams();
  return (
    <button
      onClick={() => {
        const next = new URLSearchParams(params);
        next.delete("wr");
        next.delete("wrs");
        setParams(next, { replace: true });
      }}
    >
      release copilot focus
    </button>
  );
}

function SameRunSelectionNavigation() {
  const [params, setParams] = useSearchParams();
  return (
    <>
      <button
        onClick={() => {
          const next = new URLSearchParams(params);
          next.set("active", "wrb_second");
          next.set("iteration", "2");
          setParams(next);
        }}
      >
        select second frame in URL
      </button>
      <button
        onClick={() => {
          const next = new URLSearchParams(params);
          next.delete("active");
          next.delete("iteration");
          setParams(next);
        }}
      >
        clear frame from URL
      </button>
    </>
  );
}

// Radix tabs select on mousedown, not click.
function selectRunTab(
  name: string,
  scope: Pick<typeof screen, "getByRole"> = screen,
) {
  fireEvent.mouseDown(scope.getByRole("tab", { name }), {
    button: 0,
    ctrlKey: false,
  });
}

function renderRunView(
  props: Partial<Parameters<typeof RunView>[0]> = {},
  initialEntry:
    | string
    | { pathname: string; search?: string; state?: unknown } = "/",
  compact = false,
  extra?: ReactNode,
  pageSlots: PageSlots = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // Fresh elements per (re)render so React re-runs the mocked hooks; the
  // component instances (and the MemoryRouter's URL state) are preserved.
  const makeUi = () => (
    <QueryClientProvider client={queryClient}>
      <PageSlotsProvider value={pageSlots}>
        <MemoryRouter initialEntries={[initialEntry]}>
          <StudioPaneDefaultsProvider hasBlocks={true}>
            {/* The toggles live in the pane header (StudioShell); render them
              alongside the body, under a TooltipProvider, the way the shell
              composes them. Only headerExtras (the toggles) sit under the
              compact context in production (StudioShell.tsx), not the body. */}
            <TooltipProvider delayDuration={0}>
              <StudioPaneCompactContext.Provider value={compact}>
                <RunPaneViewToggles />
              </StudioPaneCompactContext.Provider>
              {(typeof initialEntry === "string"
                ? initialEntry
                : initialEntry.pathname
              ).startsWith("/runs/") ? (
                <Routes>
                  <Route
                    path="/runs/:runId"
                    element={<RunView workflowRunId="wr_1" {...props} />}
                  />
                </Routes>
              ) : (
                <RunView workflowRunId="wr_1" {...props} />
              )}
            </TooltipProvider>
            <LocationSpy />
            {extra}
          </StudioPaneDefaultsProvider>
        </MemoryRouter>
      </PageSlotsProvider>
    </QueryClientProvider>
  );
  const view = render(makeUi());
  return { ...view, rerenderRunView: () => view.rerender(makeUi()) };
}

afterEach(() => {
  cleanup();
  mocks.workflowRun = undefined;
  mocks.timeline = undefined;
  mocks.onboarding = null;
  mocks.recoverySurfaceEnabled = false;
  mocks.isPlaceholderData = false;
  mocks.runStatusFetched = true;
  mocks.statusUnavailable = false;
  mocks.refetchRunStatus.mockReset();
  mocks.refreshOnboarding.mockReset();
  mocks.posthogCapture.mockReset();
});
beforeEach(() => {
  getSpy.mockReset();
  getSpy.mockResolvedValue({ data: [] });
  useRunViewStore.getState().reset();
  useRunPaneViewStore.getState().reset();
  useStudioBrowserStore.setState({ view: "auto" });
});

describe("RunView legacy run-page parity", () => {
  test("refreshes onboarding and carries recovery context into a retry", async () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "The network request timed out",
      failure_category: [{ category: "NETWORK_TIMEOUT" }],
      workflow: {
        workflow_permanent_id: "wpid_1",
        cache_key: "cache-key",
        deleted_at: null,
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    });
    mocks.onboarding = {
      recoveryGuidanceAssignment: {
        organization_id: "org_1",
        experiment_version: "recovery-v1",
        arm: "treatment",
        eligible_run_id: "wr_1",
      },
    };
    mocks.recoverySurfaceEnabled = true;

    renderRunView({ onRetry: vi.fn() }, "/?panes=overview");

    expect(mocks.refreshOnboarding).toHaveBeenCalledWith(mocks.workflowRun);
    expect(
      await screen.findByTestId("first-run-recovery-guidance"),
    ).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry run" }));

    await waitFor(() =>
      expect(screen.getByTestId("location-pathname").textContent).toBe(
        "/agents/wpid_1/run",
      ),
    );
    expect(screen.getByTestId("location-state").textContent).toContain(
      '"recoveryGuidanceRetry":{"organizationId":"org_1","experimentVersion":"recovery-v1","arm":"treatment","eligibleRunId":"wr_1","failureCategory":"NETWORK_TIMEOUT"}',
    );
  });

  test("records retry_started after the recovery retry begins", async () => {
    seedCompletedRun({
      workflow_run_id: "wr_retry",
      status: Status.Running,
      started_at: "2026-09-15T20:00:00Z",
    });

    renderRunView(
      {},
      {
        pathname: "/runs/wr_retry",
        state: {
          recoveryGuidanceRetry: {
            organizationId: "org_1",
            experimentVersion: "recovery-v1",
            arm: "treatment",
            eligibleRunId: "wr_1",
            failureCategory: "NETWORK_TIMEOUT",
            retryRunId: "wr_retry",
          },
        },
      },
    );

    await waitFor(() =>
      expect(mocks.posthogCapture).toHaveBeenCalledWith(
        "retry_started",
        expect.objectContaining({
          eligible_run_id: "wr_1",
          retry_run_id: "wr_retry",
        }),
      ),
    );
  });
});

describe("RunView view toggles", () => {
  test("keeps status notification controls for an active run in the API & webhooks tab", async () => {
    seedRunningRun();
    renderRunView({}, "/?wr=wr_1");
    selectRunTab("API & webhooks");

    fireEvent.pointerDown(screen.getByRole("button", { name: "Notify" }), {
      button: 0,
      ctrlKey: false,
    });
    // Picking statuses is a multi-select, so the menu has to survive a toggle.
    fireEvent.click(
      await screen.findByRole("menuitemcheckbox", { name: "Running" }),
    );
    fireEvent.click(
      screen.getByRole("menuitemcheckbox", { name: "Finished (any outcome)" }),
    );

    expect(
      screen.getByRole("menuitemcheckbox", { name: "Running", checked: true }),
    ).toBeTruthy();

    // The open menu hides the rest of the tree, so read the armed trigger back
    // once it closes.
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(
      await screen.findByRole("button", {
        name: "Notify, 6 statuses selected",
      }),
    ).toBeTruthy();
  });

  test("the API & webhooks tab offers the copy commands and the webhook test inline", () => {
    seedCompletedRun();
    renderRunView({}, "/?wr=wr_1");
    selectRunTab("API & webhooks");

    expect(screen.getByRole("button", { name: "Copy cURL" })).not.toBeNull();
    expect(
      screen.getByRole("button", { name: "Copy PowerShell" }),
    ).not.toBeNull();
    expect(
      screen.getByRole("heading", { name: "Test webhook" }),
    ).not.toBeNull();
    expect(screen.getByLabelText("Webhook URL")).not.toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    // A finished run has nothing left to notify about.
    expect(screen.queryByRole("button", { name: "Notify" })).toBeNull();
  });

  test("links to the runs before and after a retry", () => {
    seedCompletedRun({
      retried_from_workflow_run_id: "wr_previous",
      retried_by_workflow_run_id: "wr_next",
    });
    renderRunView({}, "/?wr=wr_1");

    expect(
      screen
        .getByRole("link", { name: "Retried from wr_previous" })
        .getAttribute("href"),
    ).toBe("/runs/wr_previous");
    expect(
      screen
        .getByRole("link", { name: "Retried by wr_next" })
        .getAttribute("href"),
    ).toBe("/runs/wr_next");
  });

  test("opens and replaces the run subview requested by a legacy deep link", async () => {
    seedCompletedRun();
    renderRunView(
      {},
      "/?panes=overview&view=outputs&active=wrb_loop&iteration=2",
    );

    expect(useRunPaneViewStore.getState().view).toBe("outputs");
    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_loop");
    expect(useRunViewStore.getState().activeIteration).toBe(2);

    selectRunTab("Inputs");
    await waitFor(() => {
      expect(screen.getByTestId("location-search").textContent).toContain(
        "view=inputs",
      );
    });

    selectRunTab("Overview");
    await waitFor(() => {
      expect(screen.getByTestId("location-search").textContent).toContain(
        "view=timeline",
      );
    });
  });

  test("a link to the removed code view lands on the timeline", () => {
    seedCompletedRun();
    act(() => useRunPaneViewStore.getState().setView("outputs"));
    renderRunView({}, "/?panes=overview&view=code");

    expect(useRunPaneViewStore.getState().view).toBe("timeline");
  });

  test("reapplies the requested view when switching runs", () => {
    seedCompletedRun();
    const props: Partial<Parameters<typeof RunView>[0]> = {
      workflowRunId: "wr_1",
    };
    const view = renderRunView(props, "/?view=inputs");
    expect(useRunPaneViewStore.getState().view).toBe("inputs");

    props.workflowRunId = "wr_2";
    view.rerenderRunView();

    expect(useRunPaneViewStore.getState().view).toBe("inputs");
  });

  test("rehydrates frame selection when same-run URL parameters change", async () => {
    seedCompletedRun();
    renderRunView(
      {},
      "/?wr=wr_1&active=wrb_first&iteration=1",
      false,
      <SameRunSelectionNavigation />,
    );

    await waitFor(() => {
      expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_first");
      expect(useRunViewStore.getState().activeIteration).toBe(1);
    });

    fireEvent.click(
      screen.getByRole("button", { name: "select second frame in URL" }),
    );
    await waitFor(() => {
      expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_second");
      expect(useRunViewStore.getState().activeIteration).toBe(2);
    });

    fireEvent.click(
      screen.getByRole("button", { name: "clear frame from URL" }),
    );
    await waitFor(() => {
      expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
      expect(useRunViewStore.getState().activeIteration).toBeNull();
    });
  });

  test("opens Overview without writing panes when selecting a run view", async () => {
    seedCompletedRun();
    renderRunView({}, "/?wr=wr_1");

    selectRunTab("Inputs");

    await waitFor(() => {
      expect(screen.getByTestId("runtime-panes").textContent).toContain(
        "overview",
      );
      expect(screen.getByTestId("location-search").textContent).not.toContain(
        "panes=",
      );
      expect(screen.getByTestId("location-search").textContent).toContain(
        "view=inputs",
      );
    });
  });

  test("mounts the completion milestone only after a pending retry is final", () => {
    seedCompletedRun({ retry_pending: true });
    const MilestoneCard = vi.fn(() => <div data-testid="milestone-card" />);
    const overview = renderRunView({}, "/?panes=overview", false, undefined, {
      workflowRunMilestoneCard: MilestoneCard,
    });

    expect(MilestoneCard).not.toHaveBeenCalled();
    expect(overview.queryByTestId("milestone-card")).toBeNull();
    expect(
      overview.queryByRole("button", {
        name: "Watch live in the Browser pane",
      }),
    ).toBeNull();

    seedCompletedRun({ retry_pending: false });
    overview.rerenderRunView();
    expect(overview.queryByTestId("milestone-card")).not.toBeNull();
  });

  test("mounts the milestone slot on every run tab, hidden off Overview, but not in the editor", () => {
    seedCompletedRun();
    const MilestoneCard = vi.fn(({ hidden }: { hidden?: boolean }) => (
      <div data-testid="milestone-card" hidden={hidden} />
    ));
    const pageSlots = { workflowRunMilestoneCard: MilestoneCard };

    const editor = renderRunView(
      {},
      "/?panes=editor",
      false,
      undefined,
      pageSlots,
    );
    expect(MilestoneCard).not.toHaveBeenCalled();
    expect(editor.queryByTestId("milestone-card")).toBeNull();
    cleanup();

    const overview = renderRunView(
      {},
      "/?panes=overview",
      false,
      undefined,
      pageSlots,
    );
    expect(overview.getByTestId("milestone-card").hidden).toBe(false);
    for (const view of ["inputs", "outputs", "results"] as const) {
      act(() => useRunPaneViewStore.getState().setView(view));
      overview.rerenderRunView();
      expect(overview.getByTestId("milestone-card").hidden).toBe(true);
    }
  });

  test("lists downloaded files in the header, except on embedded surfaces", () => {
    seedCompletedRun({
      downloaded_files: [
        {
          url: "https://fixture.invalid/report.pdf",
          filename: "report.pdf",
          checksum: "fixture-checksum",
          file_size: 10,
          modified_at: null,
          artifact_id: null,
        },
      ],
      downloaded_file_urls: null,
    });
    const studio = renderRunView();
    expect(
      within(studio.container).getByRole("button", { name: "report.pdf" }),
    ).not.toBeNull();
    studio.unmount();

    const embedded = renderRunView({}, "/?embed=true");
    expect(
      within(embedded.container).queryByRole("button", { name: "report.pdf" }),
    ).toBeNull();
  });

  test("defaults to the Timeline view with the timeline and step detail", () => {
    seedForLoopRun();
    const { container } = renderRunView();
    const scope = within(container);

    expect(
      scope.getByRole("tab", { name: "Overview", selected: true }),
    ).not.toBeNull();
    // The timeline tree is visible by default (loop row present).
    expect(scope.queryAllByText("checkout-loop").length).toBeGreaterThan(0);
  });

  test("the Timeline view leads with the summary meta line", () => {
    seedCompletedRun({
      total_steps: 12,
      credits_used: 3,
      cached_credits_used: 2,
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_1",
          actions: [buildAction({ action_id: "act_1" })],
        }),
      ),
    ];
    const { container } = renderRunView();
    const scope = within(container);

    // status · date · duration · credits on one line — the run id lives in
    // the top bar's "View Run" tab, so the strip carries no id chip, and the
    // timeline below renders no title row of its own.
    expect(scope.queryByText("wr_1")).toBeNull();
    expect(
      scope.getAllByText("completed", { exact: false }).length,
    ).toBeGreaterThan(0);
    expect(scope.queryByText("Steps")).toBeNull();
    expect(scope.queryByText("Credits")).toBeNull();
    // The timeline list paints no title row of its own.
    expect(scope.queryByText("Timeline")).toBeNull();
    expect(scope.getByText("5 credits")).toBeTruthy();
    const metaLine = scope.getByText("5 credits").parentElement as HTMLElement;
    expect(within(metaLine).getByText("1 action")).toBeTruthy();
    expect(scope.queryByText(/^\d+ blocks?$/)).toBeNull();
  });

  test("Inputs view shows the run's input metadata, including TOTP diagnostics", () => {
    seedCompletedRun({
      webhook_callback_url: "https://example.test/hook",
      totp_verification_url: "https://example.test/totp",
      totp_identifier: "totp-identifier-1",
    });
    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Inputs", scope);
    expect(scope.getByText("Webhook")).not.toBeNull();
    expect(scope.getByText("https://example.test/hook")).not.toBeNull();
    expect(scope.getByText("TOTP URL")).not.toBeNull();
    expect(scope.getByText("https://example.test/totp")).not.toBeNull();
    expect(scope.getByText("TOTP identifier")).not.toBeNull();
    expect(scope.getByText("totp-identifier-1")).not.toBeNull();
  });

  test("browser session/profile ids live in the Inputs view, not the Timeline strip", () => {
    seedCompletedRun({
      browser_session_id: "pbs_1",
      browser_profile_id: "bp_1",
    });
    const { container } = renderRunView();
    const scope = within(container);

    expect(scope.queryByText("pbs_1")).toBeNull();
    expect(scope.queryByText("bp_1")).toBeNull();

    selectRunTab("Inputs", scope);
    expect(scope.getByText("Browser session")).not.toBeNull();
    expect(
      scope.getByRole("link", { name: "pbs_1" }).getAttribute("href"),
    ).toBe("/browser-session/pbs_1/stream");
    expect(scope.getByText("Browser profile")).not.toBeNull();
    expect(scope.getByRole("link", { name: "bp_1" }).getAttribute("href")).toBe(
      "/browser-profiles/bp_1",
    );
    expect(
      scope.getAllByRole("button", { name: "Copy to clipboard" }),
    ).toHaveLength(2);
  });

  test("a session-only run lists just the browser session in Inputs", () => {
    seedCompletedRun({ browser_session_id: "pbs_only" });
    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Inputs", scope);
    expect(
      scope.getByRole("link", { name: "pbs_only" }).getAttribute("href"),
    ).toBe("/browser-session/pbs_only/stream");
    expect(scope.queryByText("Browser profile")).toBeNull();
  });

  test("Inputs view sources TOTP from task_v2 when the top-level run omits it", () => {
    seedCompletedRun({
      totp_verification_url: null,
      totp_identifier: null,
      task_v2: {
        totp_verification_url: "https://example.test/totp-v2",
        totp_identifier: "totp-identifier-v2",
      },
    });
    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Inputs", scope);
    expect(scope.getByText("TOTP URL")).not.toBeNull();
    expect(scope.getByText("https://example.test/totp-v2")).not.toBeNull();
    expect(scope.getByText("TOTP identifier")).not.toBeNull();
    expect(scope.getByText("totp-identifier-v2")).not.toBeNull();
  });

  test("Inputs view omits TOTP rows when the run carries no TOTP config", () => {
    seedCompletedRun({
      webhook_callback_url: "https://example.test/hook",
    });
    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Inputs", scope);
    expect(scope.getByText("Webhook")).not.toBeNull();
    expect(scope.queryByText("TOTP URL")).toBeNull();
    expect(scope.queryByText("TOTP identifier")).toBeNull();
  });

  test("Inputs and Outputs stay visible without data and show empty states", () => {
    seedCompletedRun();
    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Inputs", scope);
    // Unset settings are hidden rather than shown as dashes.
    expect(scope.queryByText("Started by")).toBeNull();
    expect(scope.queryByText("—")).toBeNull();

    selectRunTab("Outputs", scope);
    expect(scope.getByText("No output captured for this run")).not.toBeNull();
  });

  test("definition block prompts stay out of the Inputs tab, and their variables open where the value lives", () => {
    seedCompletedRun({
      parameters: { vendor: "Acme Supply", api_token: "[REDACTED_SECRET]" },
      outputs: {
        extract_invoice_output: {
          total: 12,
          rows: [{ invoice: "INV-7", amount: 4 }],
        },
      },
      workflow: {
        workflow_definition: {
          parameters: [
            {
              key: "vendor",
              parameter_type: "workflow",
              workflow_parameter_type: "string",
            },
            {
              key: "api_token",
              parameter_type: "workflow",
              workflow_parameter_type: "string",
              sensitivity: "secret",
            },
          ],
          blocks: [
            { block_type: "code", label: "extract_invoice" },
            {
              block_type: "navigation",
              label: "navigation block",
              navigation_goal:
                "Navigate to the next synthetic step for {{ vendor }}, {{ extract_invoice_output.rows.0.invoice }}, {{ api_token }} and {{ workflow_run_id }}",
            },
          ],
          finally_block_label: null,
        },
      },
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_extract",
          workflow_run_id: "wr_1",
          block_type: "code",
          label: "extract_invoice",
          output: { total: 12, rows: [{ invoice: "INV-7", amount: 4 }] },
        }),
      ),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_nav",
          workflow_run_id: "wr_1",
          block_type: "navigation",
          label: "navigation block",
          created_at: "2026-01-01T00:00:01Z",
        }),
      ),
    ];
    const { container } = renderRunView({}, "/?active=wrb_nav");
    const scope = within(container);

    fireEvent.click(scope.getByRole("button", { name: "Prompt" }));
    expect(
      scope.getByText("workflow_run_id").closest('[role="button"]'),
    ).toBeNull();
    const secretPill = scope.getByText("api_token").parentElement!;
    expect(secretPill.getAttribute("role")).toBeNull();
    fireEvent.click(secretPill);
    fireEvent.keyDown(secretPill, { key: "Enter" });
    expect(
      scope.getByRole("tab", { name: "Inputs" }).getAttribute("aria-selected"),
    ).toBe("false");
    fireEvent.click(
      scope.getByRole("button", { name: "Show vendor in Inputs" }),
    );

    expect(
      scope.getByRole("tab", { name: "Inputs" }).getAttribute("aria-selected"),
    ).toBe("true");
    expect(container.querySelector("[data-focused]")?.textContent).toContain(
      "Acme Supply",
    );
    expect(scope.queryByText("Block prompts")).toBeNull();
    expect(scope.queryByText(/Navigate to the next synthetic step/)).toBeNull();

    selectRunTab("Overview", scope);
    fireEvent.click(scope.getByRole("button", { name: "Prompt" }));
    fireEvent.keyDown(
      scope.getByRole("button", {
        name: "Show extract_invoice_output.rows.0.invoice in Outputs",
      }),
      { key: "Enter" },
    );

    expect(
      scope.getByRole("tab", { name: "Outputs" }).getAttribute("aria-selected"),
    ).toBe("true");
    const focused = container.querySelectorAll("[data-focused]");
    expect(focused).toHaveLength(1);
    expect(focused[0]?.textContent).toContain("invoice");
    expect(focused[0]?.textContent).toContain("INV-7");
    expect(scope.getByTestId("location-search").textContent).toContain(
      "active=wrb_extract",
    );
  });
});

describe("RunView cold-open selection", () => {
  function seedTerminalRunWithActions() {
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_1",
          label: "goto-block",
          // Newest-first, matching the API; the filmstrip reverses per block.
          actions: [
            buildAction({ action_id: "act_2", action_order: 1 }),
            buildAction({ action_id: "act_1", action_order: 0 }),
          ],
        }),
      ),
    ];
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Completed,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  test("a terminal ?wr= deep link with no ?active= selects the last item", () => {
    seedTerminalRunWithActions();
    const { getByTestId } = renderRunView({}, "/?wr=wr_1");

    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_2");
    expect(getByTestId("location-search").textContent).toContain("active=");
  });

  test("turning mirroring off (the Doc took the editor) clears the selection from the URL", () => {
    seedTerminalRunWithActions();
    const props = { mirrorSelectionToUrl: true };
    const { getByTestId, rerenderRunView } = renderRunView(props, "/?wr=wr_1");
    expect(getByTestId("location-search").textContent).toContain("active=");

    props.mirrorSelectionToUrl = false;
    rerenderRunView();

    expect(getByTestId("location-search").textContent).not.toContain("active=");
  });

  test("a terminal /runs/{wr} short link with no ?active= selects the last item", () => {
    seedTerminalRunWithActions();
    renderRunView({}, "/runs/wr_1");

    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_2");
  });

  test("an explicit ?active= deep link wins over the last-item default", () => {
    seedTerminalRunWithActions();
    renderRunView({}, "/?wr=wr_1&active=act_1");

    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_1");
  });

  test("a terminal Ember-focused run stays unselected through release", () => {
    seedTerminalRunWithActions();
    const view = renderRunView(
      {},
      "/?wr=wr_1&wrs=ember",
      false,
      <ReleaseEmberRunFocus />,
    );

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(view.getByTestId("location-search").textContent).not.toContain(
      "active=",
    );

    fireEvent.click(
      view.getByRole("button", { name: "release copilot focus" }),
    );

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(view.getByTestId("location-search").textContent).not.toContain(
      "active=",
    );
  });

  test("a still-running run keeps following the live edge", () => {
    seedRunningRun();
    renderRunView({}, "/?wr=wr_1");

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
  });

  test("a block-iterate link (?bl=) keeps its live surface unselected", () => {
    seedTerminalRunWithActions();
    renderRunView({}, "/?wr=wr_1&bl=goto-block");

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
  });

  test("does not auto-pin from the previous run's placeholder frames on a run switch", () => {
    // Mid-switch to wr_2: keepPreviousData still serves the OLD run's finalized
    // data + frames, flagged placeholder. Auto-pin must wait for wr_2's real
    // payload rather than lock this run's one-shot to the stale last frame.
    seedTerminalRunWithActions();
    mocks.isPlaceholderData = true;
    const view = renderRunView({ workflowRunId: "wr_2" }, "/?wr=wr_2");

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();

    // Real data arrives (no longer placeholder): now the one-shot decides.
    mocks.isPlaceholderData = false;
    view.rerenderRunView();

    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_2");
  });
});

describe("RunView canvas selection sync", () => {
  function seedTwoBlockRun() {
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_login",
          label: "login",
          actions: [buildAction({ action_id: "act_login" })],
        }),
      ),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_checkout",
          label: "checkout",
          actions: [buildAction({ action_id: "act_checkout" })],
        }),
      ),
    ];
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Completed,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  test("selecting a block on the canvas moves ?active= onto that block", () => {
    // ?active= is what the Browser pane follows (useRunVisuals), so this is the
    // whole canvas → run → screenshot chain, not just the store write.
    seedTwoBlockRun();
    const { getByTestId, getByRole } = renderRunView(
      {},
      "/?wr=wr_1&panes=editor,overview",
      false,
      <SelectBlockOnCanvas label="login" />,
    );
    // Cold open auto-pins the last item, in the OTHER block.
    expect(getByTestId("location-search").textContent).not.toContain(
      "active=wrb_login",
    );

    fireEvent.click(getByRole("button", { name: /canvas: select login/ }));

    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_login");
    expect(getByTestId("location-search").textContent).toContain(
      "active=wrb_login",
    );
  });

  test("leaves the run selection alone while the editor pane is closed", () => {
    seedTwoBlockRun();
    const { getByTestId, getByRole } = renderRunView(
      {},
      "/?wr=wr_1&panes=overview",
      false,
      <SelectBlockOnCanvas label="login" />,
    );

    fireEvent.click(getByRole("button", { name: /canvas: select login/ }));

    expect(getByTestId("location-search").textContent).not.toContain(
      "active=wrb_login",
    );
  });

  test("authoring a block writes no run reference while the Run pane is closed", () => {
    // The edit layout: no run in the URL, Run pane closed, RunView still mounted.
    // Writing ?active= here would make the search run-class and open the run
    // surfaces, so one click on the canvas dropped the user into the last run.
    seedTwoBlockRun();
    const { getByTestId, getByRole } = renderRunView(
      {},
      "/?panes=editor,browser",
      false,
      <SelectBlockOnCanvas label="login" />,
    );

    fireEvent.click(getByRole("button", { name: /canvas: select login/ }));

    const search = getByTestId("location-search").textContent ?? "";
    expect(search).not.toContain("active=");
    expect(search).not.toContain("wr=");
  });
});

describe("RunView live-watch terminal transition", () => {
  function seedWatchedRun(status: Status) {
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_1",
          label: "goto-block",
          // Newest-first, matching the API; the filmstrip reverses per block.
          actions: [
            buildAction({ action_id: "act_2", action_order: 1 }),
            buildAction({ action_id: "act_1", action_order: 0 }),
          ],
        }),
      ),
    ];
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status,
      browser_session_id: "pbs_1",
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  test("a watched run finishing lands the selection on the last item and closes the rows it opened", () => {
    seedWatchedRun(Status.Running);
    const view = renderRunView({}, "/?wr=wr_1");
    const chevrons = () =>
      view
        .getAllByRole("button", { name: /^(Expand|Collapse)$/ })
        .map((button) => button.getAttribute("aria-label"));
    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(chevrons()).toEqual(["Collapse"]);
    const insideRow = view.container.querySelector<HTMLElement>(
      '[data-state="open"] button, [data-state="open"] [tabindex="0"]',
    )!;
    insideRow.focus();

    mocks.timeline = [
      ...(mocks.timeline as Array<WorkflowRunTimelineItem>),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_2",
          label: "search_records",
          status: Status.Running,
          created_at: "2026-01-01T00:01:00Z",
          actions: [buildAction({ action_id: "act_3", action_order: 0 })],
        }),
      ),
    ];
    view.rerenderRunView();
    expect(chevrons()).toEqual(["Expand", "Collapse"]);
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Expand");
    fireEvent.click(view.getAllByRole("button", { name: "Expand" })[0]!);
    expect(chevrons()).toEqual(["Collapse", "Collapse"]);

    const timeline = mocks.timeline;
    seedWatchedRun(Status.Completed);
    mocks.timeline = timeline;
    view.rerenderRunView();

    // The pin + ?active= hand the Browser pane's auto view to the machine,
    // which resolves scrubbing to Screenshots on the final item.
    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_3");
    expect(view.getByTestId("location-search").textContent).toContain(
      "active=act_3",
    );
    expect(useStudioBrowserStore.getState().view).toBe("auto");
    expect(chevrons()).toEqual(["Collapse", "Expand"]);
  });

  test("an Ember-focused watched run stays unselected when it finishes", () => {
    seedWatchedRun(Status.Running);
    const view = renderRunView({}, "/?wr=wr_1&wrs=ember");

    seedWatchedRun(Status.Completed);
    view.rerenderRunView();

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(view.getByTestId("location-search").textContent).not.toContain(
      "active=",
    );
  });

  test("an explicit timeline pin still wins during Ember focus", () => {
    seedWatchedRun(Status.Running);
    const view = renderRunView({}, "/?wr=wr_1&wrs=ember");

    act(() => useRunViewStore.getState().pinFrame("act_1"));

    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_1");
    expect(view.getByTestId("location-search").textContent).toContain(
      "active=act_1",
    );

    seedWatchedRun(Status.Completed);
    view.rerenderRunView();
    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_1");
  });

  test("a view pill pinned mid-watch is never overridden at run end", () => {
    seedWatchedRun(Status.Running);
    const view = renderRunView({}, "/?wr=wr_1");
    useStudioBrowserStore.getState().setView("recording");

    seedWatchedRun(Status.Completed);
    view.rerenderRunView();

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(useStudioBrowserStore.getState().view).toBe("recording");
  });

  test("a timeline pin made mid-watch is never overridden at run end", () => {
    seedWatchedRun(Status.Running);
    const view = renderRunView({}, "/?wr=wr_1");
    act(() => useRunViewStore.getState().pinFrame("act_1"));

    seedWatchedRun(Status.Completed);
    view.rerenderRunView();

    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_1");

    // Watched here, then failed: the block it stopped on is not auto-opened.
    seedWatchedRun(Status.Failed);
    mocks.timeline = [
      ...(mocks.timeline as Array<WorkflowRunTimelineItem>),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_2",
          label: "search_records",
          status: Status.Failed,
          created_at: "2026-01-01T00:01:00Z",
          actions: [buildAction({ action_id: "act_3", action_order: 0 })],
        }),
      ),
    ];
    view.rerenderRunView();
    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_1");
    expect(
      view
        .getAllByRole("button", { name: /^(Expand|Collapse)$/ })
        .map((button) => button.getAttribute("aria-label")),
    ).toEqual(["Collapse", "Expand"]);
  });
});

describe("RunView failed blocks of a run that continued", () => {
  function seedContinuedLoopFailure(
    runStatus: Status = Status.Completed,
    errorCode = "user_code_error",
    blockRunId = "wr_1",
  ) {
    seedCompletedRun({ status: runStatus });
    const failedRow = buildBlock({
      workflow_run_block_id: "wrb_row0",
      workflow_run_id: blockRunId,
      parent_workflow_run_block_id: "wrb_loop",
      label: "fill_policy_dates",
      block_type: "code",
      status: Status.Failed,
      continue_on_failure: true,
      current_index: 0,
      error_codes: [errorCode],
      failure_reason: "CodeBlock failed with ValueError at line 4: missing.",
      output: {
        code_failure: {
          exception_class: "ValueError",
          message: "missing.",
          line: 4,
        },
      },
      created_at: "2026-06-10T00:00:10Z",
    });
    const okRow = buildBlock({
      workflow_run_block_id: "wrb_row1",
      workflow_run_id: blockRunId,
      parent_workflow_run_block_id: "wrb_loop",
      label: "fill_policy_dates",
      block_type: "code",
      status: Status.Completed,
      current_index: 1,
      created_at: "2026-06-10T00:00:20Z",
    });
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop",
      workflow_run_id: "wr_1",
      block_type: "for_loop",
      label: "each_row",
      status: Status.Failed,
      continue_on_failure: true,
      created_at: "2026-06-10T00:00:00Z",
    });
    mocks.timeline = [
      buildBlockItem(loop, [buildBlockItem(failedRow), buildBlockItem(okRow)]),
    ];
  }

  test("a completed run names its failed block runs and jumps to the first", () => {
    seedContinuedLoopFailure();
    const onFix = vi.fn();
    const { container, getByTestId, queryByTestId } = renderRunView({
      onFix,
      onRetry: vi.fn(),
    });

    expect(queryByTestId("run-failure-line")).toBeNull();
    const line = within(getByTestId("run-continued-failures-line"));
    expect(
      line.getByText(
        "Completed. 1 block run failed and the run continued past it.",
      ),
    ).not.toBeNull();
    fireEvent.click(line.getByRole("button", { name: /fill_policy_dates/ }));
    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_row0");

    const card = within(
      within(container).getByRole("region", { name: "Selected block" }),
    );
    expect(card.getByText("fill_policy_dates")).not.toBeNull();
    // Outputs names the block's error; a Fix stands only on the failure line.
    expect(card.getByText("missing.")).not.toBeNull();
    expect(card.queryByRole("button", { name: "Fix with Ember" })).toBeNull();
    expect(card.queryByRole("tab")).toBeNull();
  });

  test("a completed run without failed blocks shows no continued-failures line", () => {
    seedCompletedRun();
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_ok",
          status: Status.Completed,
        }),
      ),
    ];
    const { queryByTestId } = renderRunView({ onFix: vi.fn() });

    expect(queryByTestId("run-continued-failures-line")).toBeNull();
  });
});

describe("RunView failure presentation", () => {
  // A code block that killed the run, preceded in the (newest-first) timeline
  // by a block that still ran after it — so the last frame is NOT the failure.
  function seedFailedCodeRun(
    blockFailureReason = "CodeBlock failed with NameError at line 6: name 'min' is not defined.",
    errorCode = "user_code_error",
  ) {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: `code block failed. failure reason: ${blockFailureReason}`,
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_cleanup",
          label: "cleanup",
          status: Status.Completed,
          actions: [buildAction({ action_id: "act_cleanup", action_order: 0 })],
        }),
      ),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_code",
          label: "scrape-prices",
          block_type: "code",
          status: Status.Failed,
          error_codes: [errorCode],
          failure_reason: blockFailureReason,
        }),
      ),
    ];
  }

  test("leads with the failure headline and working Fix and Retry CTAs", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "Login page rejected the credentials",
    });
    const onFix = vi.fn();
    const onRetry = vi.fn();
    const { container, getByTestId } = renderRunView({ onFix, onRetry });
    const line = within(getByTestId("run-failure-line"));

    expect(
      line.getByText("Login page rejected the credentials"),
    ).not.toBeNull();
    fireEvent.click(line.getByRole("button", { name: "Fix with Ember" }));
    expect(onFix).toHaveBeenCalledTimes(1);
    fireEvent.click(line.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    // The card is gone: nothing on the page announces itself as an alert.
    expect(within(container).queryByRole("alert")).toBeNull();
  });

  test("keeps mutation controls out of embedded failure views", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "Login page rejected the credentials",
    });
    const { getByTestId } = renderRunView(
      { onFix: vi.fn(), onRetry: vi.fn() },
      "/?embed=true",
    );
    const line = within(getByTestId("run-failure-line"));

    expect(line.queryByRole("button", { name: "Fix with Ember" })).toBeNull();
    expect(line.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  test("Fix passes the failing block's label", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "Login page rejected the credentials",
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_checkout",
          label: "checkout",
          status: Status.Failed,
        }),
      ),
    ];
    const onFix = vi.fn();
    const { container } = renderRunView({ onFix, onRetry: vi.fn() });

    fireEvent.click(
      within(container).getByRole("button", { name: "Fix with Ember" }),
    );

    expect(onFix.mock.calls[0]?.[0]).toBe("checkout");
  });

  test("offers no repair while the previous run's payload is still on screen", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "Login page rejected the credentials",
    });
    mocks.isPlaceholderData = true;

    const { container } = renderRunView({ onFix: vi.fn(), onRetry: vi.fn() });

    expect(
      within(container).queryByRole("button", { name: "Fix with Ember" }),
    ).toBeNull();
  });

  test("keeps the technical detail one hover away from the headline", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason:
        "for_loop block failed. failure reason: Failed to execute code block. Reason: Exception: boom\\n\\tstack trace",
    });
    const { getByTestId } = renderRunView();
    const line = within(getByTestId("run-failure-line"));

    const headline = line.getByText("Failed to execute code block");
    expect(headline.getAttribute("title")).toContain(
      "Exception: boom\n  stack trace",
    );
    expect(headline.getAttribute("title")).not.toContain("\\n");
    expect(headline.getAttribute("title")).not.toContain("\\t");
    expect(line.queryByText(/Exception: boom/)).toBeNull();
  });

  test("names the run's error code on the Overview, with its message on hover", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason:
        "login block failed. failure reason: The site is down for maintenance.",
      errors: [
        {
          error_code: "WEBSITE_DOWN",
          reasoning: "The site returned a maintenance page.",
        },
      ],
    });
    const { getByTestId } = renderRunView();
    const line = within(getByTestId("run-failure-line"));

    // No Outputs click: triage reads the code off the Overview itself.
    expect(line.getByText("WEBSITE_DOWN").getAttribute("title")).toBe(
      "The site returned a maintenance page.",
    );
    expect(line.getByText("The site is down for maintenance.")).not.toBeNull();
  });

  test("names each error code once and holds a long list to three", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "The run failed",
      errors: [
        { error_code: "WEBSITE_DOWN", reasoning: "First iteration." },
        { error_code: "WEBSITE_DOWN", reasoning: "Second iteration." },
        { error_code: "REACH_MAX_RETRIES" },
        { error_code: "NAVIGATION_FAILED" },
        { error_code: "DATA_UNAVAILABLE" },
      ],
    });
    const { getByTestId } = renderRunView();
    const line = within(getByTestId("run-failure-line"));

    expect(line.getAllByText("WEBSITE_DOWN")).toHaveLength(1);
    expect(line.getByText("WEBSITE_DOWN").getAttribute("title")).toBe(
      "First iteration.",
    );
    expect(line.getByText("REACH_MAX_RETRIES")).not.toBeNull();
    expect(line.getByText("NAVIGATION_FAILED")).not.toBeNull();
    expect(line.queryByText("DATA_UNAVAILABLE")).toBeNull();
    expect(line.getByText("+1 more")).not.toBeNull();
  });

  test("shows no failure line for a user-canceled run", () => {
    seedCompletedRun({
      status: Status.Canceled,
      failure_reason: "canceled by user",
    });
    const { container, queryByTestId } = renderRunView();
    const scope = within(container);

    expect(scope.queryByText("canceled by user")).toBeNull();
    expect(queryByTestId("run-failure-line")).toBeNull();
  });

  test("the failure line states the headline and the failing block's card names the block", () => {
    seedFailedCodeRun();
    const { container, getByTestId } = renderRunView({
      onFix: vi.fn(),
      onRetry: vi.fn(),
    });
    const line = within(getByTestId("run-failure-line"));

    expect(line.getByText("The block's code raised an error")).not.toBeNull();
    expect(line.queryByRole("button", { name: "scrape-prices" })).toBeNull();
    // The facts and the disclosure live on the block.
    expect(line.queryByText("Technical details")).toBeNull();

    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_code");
    const scope = within(container);
    const card = within(scope.getByRole("region", { name: "Selected block" }));
    expect(card.getByText("scrape-prices")).not.toBeNull();
    expect(scope.queryByText("Technical details")).toBeNull();
    expect(
      scope.getAllByRole("button", { name: "Fix with Ember" }),
    ).toHaveLength(1);
  });

  test("a failed run's deep link lands on the failing block, not the last item", () => {
    seedFailedCodeRun();
    renderRunView({}, "/?wr=wr_1");
    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_code");
  });

  test("landing on a failed run opens only the block it stopped on until the user picks a nested item", () => {
    const reason = "CodeBlock failed with NameError at line 6";
    seedFailedCodeRun(reason);
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_cleanup",
          label: "cleanup",
          status: Status.Completed,
          actions: [buildAction({ action_id: "act_cleanup", action_order: 0 })],
        }),
      ),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_code",
          label: "scrape-prices",
          block_type: "code",
          status: Status.Failed,
          error_codes: ["user_code_error"],
          failure_reason: reason,
          actions: [buildAction({ action_id: "act_code", action_order: 0 })],
        }),
      ),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_later",
          label: "notify",
          status: Status.Failed,
          actions: [buildAction({ action_id: "act_later", action_order: 0 })],
        }),
      ),
    ];
    // Coming back to the run serves its cached status, still "running", until
    // the refetch lands; that stale status must not start a live follow.
    const failedRun = mocks.workflowRun as { status: Status };
    mocks.workflowRun = { ...failedRun, status: Status.Running };
    mocks.runStatusFetched = false;
    const { container, rerenderRunView } = renderRunView({}, "/?wr=wr_1");
    mocks.workflowRun = failedRun;
    mocks.runStatusFetched = true;
    rerenderRunView();
    const scope = within(container);

    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_code");
    const chevrons = () =>
      scope
        .getAllByRole("button", { name: /^(Expand|Collapse)$/ })
        .map((button) => button.getAttribute("aria-label"));
    expect(chevrons()).toEqual(["Expand", "Collapse", "Expand"]);

    act(() => useRunViewStore.getState().pinFrame("act_cleanup"));
    expect(chevrons()).toEqual(["Collapse", "Collapse", "Expand"]);
  });

  test("a failed Ember-focused run does not auto-pin its failing block", () => {
    seedFailedCodeRun();
    const { getByTestId } = renderRunView({}, "/?wr=wr_1&wrs=ember");

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(getByTestId("location-search").textContent).not.toContain("active=");
  });

  test("an Ember-focused latest failed run does not auto-pin its failing block", () => {
    seedFailedCodeRun();
    const { getByTestId } = renderRunView({}, "/?wrs=ember");

    expect(useRunViewStore.getState().pinnedFrameId).toBeNull();
    expect(getByTestId("location-search").textContent).not.toContain("active=");
  });

  test("a failed latest-run Studio open lands on the failing block", () => {
    seedFailedCodeRun();
    const { getByTestId } = renderRunView();

    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_code");
    expect(getByTestId("location-search").textContent).toContain(
      "active=wrb_code",
    );
  });

  test("a finally-only failure lands on its block", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "cleanup failed: Invalid master password",
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: "cleanup" },
      },
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_cleanup",
          label: "cleanup",
          status: Status.Failed,
          failure_reason: "cleanup failed: Invalid master password",
        }),
      ),
    ];

    const { getByTestId } = renderRunView();
    const line = within(getByTestId("run-failure-line"));
    expect(line.queryByRole("button", { name: "cleanup" })).toBeNull();

    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_cleanup");
  });

  function renderFailureLine(errorCodes: Array<RunErrorCode>) {
    return render(
      <RunFailureLine
        errorCodes={errorCodes}
        headline="Login page asked for a verification code"
        detail={null}
        tips={[]}
      >
        {null}
      </RunFailureLine>,
    );
  }

  test("the failure line shows the run's error codes under the reason", () => {
    renderFailureLine([{ code: "no_2fa", message: "No 2FA method set up" }]);
    const line = within(screen.getByTestId("run-failure-line"));
    expect(
      line.getByText("Login page asked for a verification code"),
    ).toBeTruthy();
    expect(line.getByText("no_2fa").getAttribute("title")).toBe(
      "No 2FA method set up",
    );
  });

  test("the failure line has no second line when the run has no error code", () => {
    renderFailureLine([]);
    const line = screen.getByTestId("run-failure-line");
    expect(line.querySelector("code")).toBeNull();
    expect(line.querySelectorAll("p")).toHaveLength(1);
  });

  describe("the failure reason clamp", () => {
    const longReason =
      "The login page rejected the stored credential and then asked for a one-time verification code that was never delivered. ".repeat(
        4,
      );

    function mockHeadlineOverflow(overflowing: boolean) {
      const scroll = vi
        .spyOn(HTMLElement.prototype, "scrollHeight", "get")
        .mockImplementation(function (this: HTMLElement) {
          return this.tagName === "P" && overflowing ? 80 : 40;
        });
      const client = vi
        .spyOn(HTMLElement.prototype, "clientHeight", "get")
        .mockReturnValue(40);
      onTestFinished(() => {
        scroll.mockRestore();
        client.mockRestore();
      });
    }

    function failedRun(id: string) {
      return {
        workflow_run_id: id,
        status: Status.Failed,
        retry_pending: false,
      } as unknown as WorkflowRunStatusApiResponseWithWorkflow;
    }

    function renderClampedLine(
      headline: string,
      workflowRun?: WorkflowRunStatusApiResponseWithWorkflow,
    ) {
      const element = (run?: WorkflowRunStatusApiResponseWithWorkflow) => (
        <RunFailureLine
          workflowRun={run}
          errorCodes={[
            { code: "no_2fa", message: null },
            { code: "login_failed", message: null },
            { code: "session_expired", message: null },
          ]}
          headline={headline}
          detail={null}
          tips={[]}
        >
          <button type="button">Fix with Ember</button>
          <button type="button">Retry</button>
        </RunFailureLine>
      );
      const result = render(element(workflowRun));
      return {
        ...result,
        rerenderWith: (run?: WorkflowRunStatusApiResponseWithWorkflow) =>
          result.rerender(element(run)),
      };
    }

    function expectCodesAndActions() {
      const line = within(screen.getByTestId("run-failure-line"));
      for (const code of ["no_2fa", "login_failed", "session_expired"]) {
        expect(line.getByText(code)).toBeTruthy();
      }
      expect(line.getByRole("button", { name: "Fix with Ember" })).toBeTruthy();
      expect(line.getByRole("button", { name: "Retry" })).toBeTruthy();
    }

    test("a reason that fits has no toggle and stays clamped", () => {
      mockHeadlineOverflow(false);
      renderClampedLine("Login page asked for a verification code");
      const line = within(screen.getByTestId("run-failure-line"));
      expect(line.queryByRole("button", { name: "Show more" })).toBeNull();
      expect(
        line
          .getByText("Login page asked for a verification code")
          .classList.contains("line-clamp-2"),
      ).toBe(true);
      expectCodesAndActions();
    });

    test("an overflowing reason toggles between two lines and the full text", () => {
      mockHeadlineOverflow(true);
      renderClampedLine(longReason.trim());
      const line = within(screen.getByTestId("run-failure-line"));
      const headline = line.getByText(longReason.trim());
      const toggle = line.getByRole("button", { name: "Show more" });
      expect(toggle.getAttribute("aria-expanded")).toBe("false");
      expect(headline.classList.contains("line-clamp-2")).toBe(true);
      expectCodesAndActions();

      fireEvent.click(toggle);
      const less = line.getByRole("button", { name: "Show less" });
      expect(less.getAttribute("aria-expanded")).toBe("true");
      expect(headline.classList.contains("line-clamp-2")).toBe(false);
      expectCodesAndActions();

      fireEvent.click(less);
      expect(
        line
          .getByRole("button", { name: "Show more" })
          .getAttribute("aria-expanded"),
      ).toBe("false");
      expect(headline.classList.contains("line-clamp-2")).toBe(true);
    });

    test("the expanded reason stays open on the same run and collapses for another run", () => {
      mockHeadlineOverflow(true);
      const { rerenderWith } = renderClampedLine(
        longReason.trim(),
        failedRun("wr_a"),
      );
      fireEvent.click(screen.getByRole("button", { name: "Show more" }));

      rerenderWith(failedRun("wr_a"));
      expect(screen.getByRole("button", { name: "Show less" })).toBeTruthy();

      rerenderWith(failedRun("wr_b"));
      expect(screen.getByRole("button", { name: "Show more" })).toBeTruthy();
      expect(
        screen.getByText(longReason.trim()).classList.contains("line-clamp-2"),
      ).toBe(true);
    });
  });

  test("a sandbox fault offers a retry instead of an Ember fix", () => {
    seedFailedCodeRun(
      "Secure CodeBlock runner is unavailable. Please retry.",
      "runner_unavailable",
    );
    const onFix = vi.fn();
    const onRetry = vi.fn();
    const { getByTestId } = renderRunView({ onFix, onRetry });
    const line = within(getByTestId("run-failure-line"));

    expect(line.getByText("The code sandbox was unreachable")).not.toBeNull();
    expect(line.queryByRole("button", { name: "Fix with Ember" })).toBeNull();

    const retry = line.getByRole("button", { name: "Retry" });
    expect(retry.className).toContain("bg-cta");
    fireEvent.click(retry);
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  test("an input reassembly memory limit offers a retry instead of an Ember fix", () => {
    seedFailedCodeRun(
      "CodeBlock inputs exhausted the sandbox memory limit before the block started.",
      "parameter_reassembly_memory_limit_exceeded",
    );
    const { getByTestId } = renderRunView({ onFix: vi.fn(), onRetry: vi.fn() });
    const line = within(getByTestId("run-failure-line"));

    expect(line.queryByRole("button", { name: "Fix with Ember" })).toBeNull();
    expect(line.getByRole("button", { name: "Retry" })).not.toBeNull();
  });

  test("a code memory limit still offers an Ember fix", () => {
    seedFailedCodeRun(
      "CodeBlock exceeded the configured memory limit.",
      "memory_limit_exceeded",
    );
    const { getByTestId } = renderRunView({ onFix: vi.fn(), onRetry: vi.fn() });
    const line = within(getByTestId("run-failure-line"));

    expect(line.getByRole("button", { name: "Fix with Ember" })).not.toBeNull();
  });

  test("a code block that continued on failure does not retitle the line", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "task block failed. failure reason: Login rejected",
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_code",
          block_type: "code",
          status: Status.Failed,
          continue_on_failure: true,
          error_codes: ["runner_unavailable"],
          failure_reason:
            "Secure CodeBlock runner is unavailable. Please retry.",
        }),
      ),
    ];
    const { getByTestId } = renderRunView();
    const line = within(getByTestId("run-failure-line"));

    expect(line.getByText("Login rejected")).not.toBeNull();
    expect(line.queryByText(/code sandbox was unreachable/)).toBeNull();
  });

  test("hides the failure line outside the Timeline view", async () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "Login page rejected the credentials",
    });
    const { container, queryByTestId } = renderRunView();
    const scope = within(container);

    expect(
      scope.getByText("Login page rejected the credentials"),
    ).not.toBeNull();

    selectRunTab("Outputs", scope);
    expect(queryByTestId("run-failure-line")).toBeNull();
    expect(scope.queryByText("Login page rejected the credentials")).toBeNull();

    cleanup();
    const reason =
      "Couldn't use the Google account.\nFix: pick one that everyone in your organization can use, or ask its owner to share it, or to save the workflow and run it in the app.\nAccount: “Reports”, connected by Dana Lee for their own runs only.\n" +
      "credential_id 'goac_1' can't be used by this run: this Google account is personal, so only runs started by the person who connected it, on a version of the workflow they saved, can use it. If you connected it, open and save the workflow, then run it again. Runs started with an API key, or by a schedule made with one, need an account shared with the organization: the person who connected it chooses Share with organization on the Integrations page.";
    seedCompletedRun({
      status: Status.Failed,
      failure_reason:
        "google_sheets_write block failed. failure reason: " + reason,
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          label: "write_report",
          status: Status.Failed,
          failure_reason: reason,
        }),
      ),
    ];
    renderRunView(
      { onFix: vi.fn(), onRetry: vi.fn() },
      "/?wr=wr_1",
      false,
      undefined,
      { useOrganizationName: () => "Acme Health" },
    );
    const failure = within(screen.getByTestId("run-failure-line"));
    expect(failure.getByText(/everyone in Acme Health/)).toBeTruthy();
    expect(failure.queryByText("Fix with Ember")).toBeNull();
    expect(failure.getByRole("button", { name: "Retry" })).toBeTruthy();
    useWorkflowBlockSearchStore.getState().registerHandle({
      getTargets: () => [
        { nodeId: "node-write", label: "write_report", blockType: null },
      ],
      focusBlock: () => {},
    });
    let committed = false;
    useWorkflowYamlEditorStore.setState({
      active: true,
      draft: "edited",
      commit: async () => committed,
    });
    const { setWorkflowPanelState, workflowPanelState: initialPanel } =
      useWorkflowPanelStore.getState();
    onTestFinished(() => {
      useWorkflowBlockSearchStore.getState().registerHandle(null);
      useWorkflowYamlEditorStore.setState(
        useWorkflowYamlEditorStore.getInitialState(),
      );
      useLocateBlockStore.getState().clearLocate();
      setWorkflowPanelState(initialPanel);
    });
    const emberReview = {
      active: false,
      content: "history",
      data: { showComparison: true, mode: "ember" },
    } as const;
    act(() => setWorkflowPanelState(emberReview));
    expect(failure.queryByText("Choose account")).toBeNull();
    act(() => setWorkflowPanelState({ active: false, content: "history" }));
    const choose = failure.getByRole("button", { name: "Choose account" });
    fireEvent.click(choose);
    expect(screen.getByTestId("location-search").textContent).toContain(
      "selected-block=write_report",
    );
    expect(screen.getByTestId("runtime-panes").textContent).toContain("editor");
    // A YAML draft with an error stays on screen.
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(useLocateBlockStore.getState().request).toBeNull();
    committed = true;
    setWorkflowPanelState({
      active: true,
      content: "history",
      data: { showComparison: true, mode: "history" },
    });
    fireEvent.click(choose);
    await waitFor(() =>
      expect(useLocateBlockStore.getState().request).toMatchObject({
        nodeId: "node-write",
        openSettings: true,
      }),
    );
    const { workflowPanelState } = useWorkflowPanelStore.getState();
    expect(workflowPanelState.data?.showComparison).toBeFalsy();

    useLocateBlockStore.getState().clearLocate();
    useWorkflowYamlEditorStore.setState({
      commit: async () => {
        setWorkflowPanelState(emberReview);
        return true;
      },
    });
    fireEvent.click(choose);
    await act(async () => {
      await new Promise((resolve) => requestAnimationFrame(resolve));
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });
    expect(useLocateBlockStore.getState().request).toBeNull();
    expect(useWorkflowPanelStore.getState().workflowPanelState).toEqual(
      emberReview,
    );
  });

  test("an unlabeled failed block remains the deep-link and strip recovery target", () => {
    seedCompletedRun({
      status: Status.Failed,
      failure_reason: "Login page rejected the credentials",
    });
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_unlabeled",
          label: null,
          status: Status.Failed,
          failure_reason: "Login page rejected the credentials",
        }),
      ),
    ];
    const { container, getByTestId } = renderRunView(
      { onFix: vi.fn(), onRetry: vi.fn() },
      "/?wr=wr_1",
    );
    const line = within(getByTestId("run-failure-line"));
    const scope = within(container);

    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_unlabeled");
    expect(line.getByRole("button", { name: "Fix with Ember" })).not.toBeNull();
    expect(line.getByRole("button", { name: "Retry" })).not.toBeNull();
    // The pinned block's own reason is identical to the run's, so it's fully
    // stated on the strip already: the block detail must not repeat it.
    expect(
      scope.getAllByText("Login page rejected the credentials"),
    ).toHaveLength(1);
    expect(scope.queryByText("Failure")).toBeNull();
  });
});

describe("RunView live affordances", () => {
  test("an unavailable status quietly removes live claims while polling recovers", () => {
    seedRunningRun();
    mocks.statusUnavailable = true;
    const { container } = renderRunView();
    const scope = within(container);

    expect(scope.queryByText("Run status unavailable")).toBeNull();
    expect(scope.queryByText("Status unavailable")).toBeNull();
    expect(scope.queryByText("running", { exact: false })).toBeNull();
    expect(
      scope.queryByRole("button", { name: "Watch live in the Browser pane" }),
    ).toBeNull();

    expect(scope.queryByRole("button", { name: "Retry status" })).toBeNull();
    expect(mocks.refetchRunStatus).not.toHaveBeenCalled();
  });

  test("a running run's header is one tabset: no Live chip, Notify, or API menu", () => {
    seedRunningRun();
    const { container } = renderRunView({}, "/?wr=wr_1&panes=overview");
    const scope = within(container);

    expect(
      scope
        .getAllByRole("tab")
        .map((tab) => tab.textContent)
        .slice(0, 5),
    ).toEqual(["Overview", "Results", "Inputs", "Outputs", "API & webhooks"]);
    expect(
      scope.queryByRole("button", { name: "Watch live in the Browser pane" }),
    ).toBeNull();
    expect(scope.queryByRole("button", { name: "Notify" })).toBeNull();
    expect(scope.queryByRole("button", { name: "API & Webhooks" })).toBeNull();
  });

  test("a queued run shows only the queued status pill — no Live chip, no banner", () => {
    seedCompletedRun({ status: Status.Queued });
    const { container } = renderRunView();
    const scope = within(container);

    expect(scope.getAllByText("queued", { exact: false }).length).toBe(1);
    expect(scope.queryByText(/Run queued/)).toBeNull();
    expect(
      scope.queryByRole("button", { name: "Watch live in the Browser pane" }),
    ).toBeNull();
  });

  test("a queued run reports no elapsed time in the strip or the timeline", () => {
    // created_at is always populated by the API, so only started_at can decide
    // whether the run has actually accrued elapsed time.
    seedCompletedRun({
      status: Status.Queued,
      created_at: "2026-06-30T23:59:00Z",
      queued_at: "2026-06-30T23:59:30Z",
      started_at: null,
      finished_at: null,
    });
    const { container } = renderRunView();
    const scope = within(container);

    expect(scope.queryByText(/^Ran for /)).toBeNull();
    expect(scope.queryByText(/·\s*\d+[ms]/)).toBeNull();
    expect(scope.queryByText(/·\s*—/)).toBeNull();
  });
});

describe("RunView iteration selection", () => {
  test("selecting the loop block after an iteration clears the iteration scope", async () => {
    seedForLoopRun();
    // Seed ?active= so the loop is the selected item on mount; selecting a row
    // doesn't open it, so expand it to show its iteration rows.
    const { container } = renderRunView({}, "/?active=wrb_loop");
    const scope = within(container);
    fireEvent.click(scope.getByRole("button", { name: "Expand" }));

    // Drill into iteration 2 (the timeline row).
    fireEvent.click(scope.getByText("Iteration 2"));
    // The iteration scope is shared with the Browser pane via the store.
    expect(useRunViewStore.getState().activeIteration).toBe(1);
    await waitFor(() => {
      expect(screen.getByTestId("location-search").textContent).toBe(
        "?active=wrb_loop&wr=wr_1&iteration=1",
      );
    });

    // Click the loop block row. The selection must fall back to the loop's own
    // iteration instead of staying on 2.
    const loopRow = scope
      .getAllByRole("button", { pressed: false })
      .find((button) => button.textContent?.includes("checkout-loop"));
    expect(loopRow).toBeDefined();
    fireEvent.click(loopRow!);
    expect(useRunViewStore.getState().activeIteration).toBeNull();
    await waitFor(() => {
      expect(screen.getByTestId("location-search").textContent).toBe(
        "?active=wrb_loop&wr=wr_1",
      );
    });
  }, 20_000);
});

describe("RunView timeline → editor jump", () => {
  function seedRunWithBlock(label: string) {
    mocks.timeline = [
      buildBlockItem(buildBlock({ workflow_run_block_id: "wrb_jump", label })),
    ];
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Completed,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  function registerHandle() {
    const focusBlock = vi.fn();
    useWorkflowBlockSearchStore.getState().registerHandle({
      getTargets: () => [
        { nodeId: "node-jump", label: "jump-target-block", blockType: null },
      ],
      focusBlock,
    });
    return focusBlock;
  }

  function clickBlock(container: HTMLElement) {
    const [blockButton] = within(container).getAllByText("jump-target-block");
    if (!blockButton) {
      throw new Error("timeline block did not render");
    }
    fireEvent.click(blockButton);
  }

  afterEach(() => {
    useWorkflowBlockSearchStore.getState().registerHandle(null);
  });

  test("clicking a historical block keeps its ID when the canvas mirrors its label", () => {
    const label = "jump-target-block";
    seedRunWithBlock(label);
    mocks.workflowRun = { ...(mocks.workflowRun as object), attempt: 2 };
    mocks.timeline = [
      {
        ...buildBlockItem(
          buildBlock({ workflow_run_block_id: "wrb_historical", label }),
        ),
        attempt: 1,
      },
      {
        ...buildBlockItem(
          buildBlock({ workflow_run_block_id: "wrb_current", label }),
        ),
        attempt: 2,
      },
    ];
    registerHandle();
    const { container, getByRole } = renderRunView(
      {},
      "/?wr=wr_1&panes=editor,overview&active=wrb_current",
      false,
      <SelectBlockOnCanvas label={label} />,
    );
    const historicalGroup = getByRole("button", { name: /Attempt 1/ });
    expect(historicalGroup.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(historicalGroup);
    clickBlock(container);
    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_historical");
    fireEvent.click(getByRole("button", { name: `canvas: select ${label}` }));
    expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_historical");
  });

  test("clicking a timeline block jumps the editor when the editor pane is open", () => {
    seedRunWithBlock("jump-target-block");
    const focusBlock = registerHandle();

    const { container } = renderRunView({}, "/?wr=wr_1&panes=editor,overview");
    clickBlock(container);

    expect(focusBlock).toHaveBeenCalledWith("node-jump");
  });

  test("with the Doc in the editor pane, clicking a timeline block locates it in the Doc, not the hidden canvas", () => {
    seedRunWithBlock("jump-target-block");
    const focusBlock = registerHandle();
    useWorkflowPresentationStore.setState({
      enabled: true,
      presentation: "doc",
      docMounted: true,
    });
    onTestFinished(() => {
      useWorkflowPresentationStore.setState(
        useWorkflowPresentationStore.getInitialState(),
      );
      useLocateBlockStore.getState().clearLocate();
    });

    const { container } = renderRunView({}, "/?wr=wr_1&panes=editor,overview");
    clickBlock(container);

    expect(useLocateBlockStore.getState().request?.nodeId).toBe("node-jump");
    expect(focusBlock).not.toHaveBeenCalled();
  });

  test("clicking an action row jumps the editor to the action's block and keeps the action pinned", () => {
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_jump",
          label: "jump-target-block",
          actions: [buildAction({ action_id: "act_jump" })],
        }),
      ),
    ];
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Completed,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    const focusBlock = registerHandle();

    const { container } = renderRunView(
      {},
      "/?wr=wr_1&active=wrb_jump&panes=editor,overview",
    );
    fireEvent.click(within(container).getByRole("button", { name: "Expand" }));
    // The row's name is its status glyph label, index, and sr-only action type.
    fireEvent.click(
      within(container).getByRole("button", {
        name: /^completed\s*#1\s*Click$/,
      }),
    );

    expect(focusBlock).toHaveBeenCalledWith("node-jump");
    expect(useRunViewStore.getState().pinnedFrameId).toBe("act_jump");
  });

  test("clicking a timeline block does not jump when the editor pane is closed", () => {
    seedRunWithBlock("jump-target-block");
    const focusBlock = registerHandle();

    const { container } = renderRunView({}, "/?wr=wr_1&panes=overview");
    clickBlock(container);

    expect(focusBlock).not.toHaveBeenCalled();
  });
});

describe("RunView output signals", () => {
  test.each([false, true])(
    "retries after query replacement with another partial listing=%s",
    async (partial) => {
      const initialLocation = window.location.href;
      const landing = new URL(
        "/v1/artifacts/s3-download-renewed/content?expiry=4102444800",
        window.location.origin,
      ).href;
      const renewedUrl = landing + "#downloaded";
      const download = {
        url: partial
          ? renewedUrl
          : "https://fixture.invalid/v1/artifacts/s3-download-fixture/content?expiry=1",
        filename: "report.pdf",
        checksum: "fixture-checksum",
        file_size: 10,
        modified_at: null,
        artifact_id: null,
      };
      window.history.replaceState(null, "", landing);
      onTestFinished(() =>
        window.history.replaceState(null, "", initialLocation),
      );
      seedCompletedRun({
        errors: [
          {
            error_code: "E_INVOICE_MISSING",
            reasoning: "The expected invoice was not available.",
          },
          {
            error_code: "E_PAYMENT_BLOCKED",
            confidence_float: 0.91,
          },
        ],
        downloaded_files: [download],
        downloaded_file_urls: null,
      });
      const { container, rerenderRunView } = renderRunView();
      const scope = within(container);
      mocks.refetchRunStatus
        .mockImplementationOnce(async () => {
          seedCompletedRun({
            downloaded_files: null,
            downloaded_file_urls: null,
          });
          rerenderRunView();
          return { isError: false, data: mocks.workflowRun };
        })
        .mockImplementation(async () => {
          const listed = partial
            ? {
                ...download,
                url: "https://fixture.invalid/other.pdf",
                filename: "other.pdf",
              }
            : { ...download, url: renewedUrl };
          seedCompletedRun({
            downloaded_files: [listed],
            downloaded_file_urls: [listed.url],
          });
          rerenderRunView();
          return { isError: false, data: mocks.workflowRun };
        });

      selectRunTab("Outputs", scope);

      expect(scope.getByText("Errors")).not.toBeNull();
      // A field, not an alert: no title prose, and each code renders once.
      expect(scope.queryByText("Run errors")).toBeNull();
      expect(scope.getAllByText("E_INVOICE_MISSING")).toHaveLength(1);
      expect(scope.getByText("E_PAYMENT_BLOCKED")).not.toBeNull();
      expect(
        scope.getByText("The expected invoice was not available."),
      ).not.toBeNull();
      expect(scope.queryByText("confidence_float")).toBeNull();
      expect(scope.getByText("Files")).not.toBeNull();
      expect(scope.getByText("report.pdf")).not.toBeNull();
      await act(async () => {
        fireEvent.click(
          scope.getByRole("link", { name: "Download report.pdf" }),
        );
      });
      expect(window.location.href).toBe(partial ? renewedUrl : landing);
      expect(
        scope.queryByRole("link", { name: "Download report.pdf" }),
      ).toBeNull();
      expect(scope.queryByText(/no longer available/)).toBeNull();
      window.history.replaceState(null, "", landing);
      fireEvent.click(
        scope.getByRole("button", { name: "Retry download for report.pdf" }),
      );
      await waitFor(() => expect(window.location.href).toBe(renewedUrl));
      if (partial) {
        expect(
          scope.getByRole("link", { name: "Download other.pdf" }),
        ).not.toBeNull();
        expect(
          scope.getByRole("button", { name: "Retry download for report.pdf" }),
        ).not.toBeNull();
      } else {
        expect(
          scope
            .getByRole("link", { name: "Download report.pdf" })
            .getAttribute("href"),
        ).toBe(renewedUrl);
      }
    },
  );

  test("surfaces the full run outputs below extracted information", () => {
    seedCompletedRun({
      outputs: {
        extracted_information: { answer: 42 },
        additional_output: "full-run-only",
      },
    });

    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Outputs", scope);

    expect(scope.getByText("Extracted information")).not.toBeNull();
    expect(scope.getByText("additional")).not.toBeNull();
  });

  test("the Outputs JSON view keeps a search control", () => {
    seedCompletedRun({ outputs: { a_output: { b: 1 } } });
    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Outputs", scope);
    fireEvent.mouseDown(scope.getByRole("tab", { name: "JSON" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(scope.getByRole("button", { name: "Search" })).not.toBeNull();
  });

  test("shows a code block's returned outputs when there is no extracted information", () => {
    seedCompletedRun({
      outputs: {
        get_stars_output: { star_count: 22600, evidence_text: "22.6k stars" },
        extracted_information: [],
      },
    });

    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Outputs", scope);

    expect(scope.queryByText("No output captured for this run")).toBeNull();
    expect(scope.getByText("get_stars")).not.toBeNull();
    expect(scope.getByText("22600")).not.toBeNull();
  });

  test("does not treat a user output parameter named errors as run errors", () => {
    seedCompletedRun({
      outputs: {
        errors: [{ message: "This is ordinary user output data." }],
      },
    });

    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Outputs", scope);
    expect(scope.queryByText("Errors")).toBeNull();
  });

  test("renders a genuinely omitted output as an empty Outputs state", () => {
    seedCompletedRun(sealedSavedRunReplayOverrides());

    const { container } = renderRunView();
    const scope = within(container);

    selectRunTab("Outputs", scope);
    expect(scope.getByText("No output captured for this run")).not.toBeNull();
    expect(scope.queryByText("Errors")).toBeNull();
    expect(scope.queryByText("Downloaded files")).toBeNull();
  });

  test("does not substitute persisted Ember prose for a genuinely omitted output", async () => {
    const corroboratingProse =
      "Ember found 22.9k stars, matching the value visible in the source.";
    getSpy.mockImplementation((path: string) => {
      if (path === "/ember/chat-history") {
        return Promise.resolve({
          data: {
            workflow_copilot_chat_id: "chat_1",
            chat_history: [
              {
                sender: "ai",
                content: corroboratingProse,
                created_at: "2026-08-29T11:01:20Z",
              },
            ],
            proposed_workflow: null,
            auto_accept: false,
          },
        });
      }
      return Promise.resolve({ data: [] });
    });
    seedCompletedRun(sealedSavedRunReplayOverrides());
    const emberPortal = document.createElement("div");
    document.body.appendChild(emberPortal);

    const { container } = renderRunView(
      {},
      "/",
      false,
      <WorkflowPermanentIdContext.Provider value="wpid_1">
        <EmberChat docked portalTarget={emberPortal} />
      </WorkflowPermanentIdContext.Provider>,
    );
    const runView = within(container);

    await waitFor(() =>
      expect(screen.getByText(corroboratingProse)).not.toBeNull(),
    );
    selectRunTab("Outputs", runView);

    expect(runView.getByText("No output captured for this run")).not.toBeNull();
    expect(runView.queryByText(corroboratingProse)).toBeNull();
    expect(runView.queryByText("22.9k")).toBeNull();

    emberPortal.remove();
  });
});

describe("a run whose payload is still withheld", () => {
  test("shows the loading placeholder instead of the empty-run CTA", () => {
    mocks.isPlaceholderData = true;
    const { container } = renderRunView();

    expect(container.textContent).toContain("Workflow run is loading\u2026");
    expect(container.textContent).not.toContain(
      "Run the workflow to watch it live here.",
    );
  });

  test("still states the empty-run CTA when no run is being loaded", () => {
    const { container } = renderRunView();

    expect(container.textContent).toContain(
      "Run the workflow to watch it live here.",
    );
  });

  test("does not paint a retained timeline from the previous run", () => {
    // The timeline payload carries no run id, so the identity select cannot reach
    // it — a run switch serves the prior run's rows alongside the new run.
    seedCompletedRun();
    mocks.timeline = [
      buildBlockItem(buildBlock({ label: "PreviousRunBlock" })),
    ];
    mocks.isPlaceholderData = true;
    const { container } = renderRunView();

    expect(container.textContent).not.toContain("PreviousRunBlock");
  });

  test("states the empty-run CTA once the requested run id is cleared", () => {
    // A disabled query never fetches again, so isPlaceholderData stays true for
    // as long as the pane is mounted. Without the run-id term the placeholder
    // would hold the pane on "loading" permanently.
    mocks.isPlaceholderData = true;
    const { container } = renderRunView({ workflowRunId: undefined });

    expect(container.textContent).toContain(
      "Run the workflow to watch it live here.",
    );
    expect(container.textContent).not.toContain("Workflow run is loading…");
  });
});

describe("finished-run landing", () => {
  const lastExecuted = capturedRun.blocks[0]!;
  const actionBearing = capturedRun.blocks[1]!;

  function seedCapturedCodeBlockRun(status: Status) {
    mocks.timeline = capturedRun.blocks.map((block) =>
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: block.workflow_run_block_id,
          block_type: "code",
          label: block.label,
          status: block.status as Status,
          created_at: block.created_at,
          modified_at: block.modified_at,
          actions: block.actions.map((captured) =>
            buildAction({
              action_id: captured.action_id,
              action_order: captured.action_order ?? 0,
              step_id: captured.step_id ?? "step_default",
              screenshot_artifact_id: captured.screenshot_artifact_id,
            }),
          ),
        }),
      ),
    );
    mocks.workflowRun = {
      workflow_run_id: capturedRun.workflow_run_id,
      status,
      failure_reason: status === Status.Failed ? "the run failed" : null,
      downloaded_file_urls: [],
      downloaded_files: [],
      errors: capturedRun.errors,
      outputs: capturedRun.outputs,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  test("a completed run opens on its timeline and pins the block that finished last", async () => {
    seedCapturedCodeBlockRun(Status.Completed);
    renderRunView({}, "/?wr=wr_1");

    await waitFor(() => {
      expect(useRunViewStore.getState().pinnedFrameId).toBe(
        lastExecuted.workflow_run_block_id,
      );
    });
    expect(useRunPaneViewStore.getState().view).toBe("timeline");
    expect(useRunViewStore.getState().pinnedFrameId).not.toBe(
      actionBearing.actions[actionBearing.actions.length - 1]!.action_id,
    );
  });

  test("a failed run stays on the timeline so its failure stays on screen", async () => {
    seedCapturedCodeBlockRun(Status.Failed);
    renderRunView({}, "/?wr=wr_1");

    await waitFor(() => {
      expect(useRunViewStore.getState().pinnedFrameId).not.toBeNull();
    });
    expect(useRunPaneViewStore.getState().view).toBe("timeline");
  });

  test("a completed run with nothing to show says so rather than opening an empty pane", async () => {
    seedCompletedRun({ outputs: null, errors: [{}] });
    const { container } = renderRunView({}, "/?wr=wr_1");

    await waitFor(() => {
      expect(useRunPaneViewStore.getState().view).toBe("timeline");
    });
    act(() => {
      useRunPaneViewStore.getState().setView("outputs");
    });
    expect(container.textContent).toContain("No output captured for this run");
    expect(container.textContent).not.toContain("Errors");
  });

  test("a run whose status could not be loaded says so instead of loading forever", () => {
    mocks.statusUnavailable = true;
    mocks.workflowRun = undefined;
    const { container } = renderRunView();

    expect(container.textContent).toContain("This run could not be loaded.");
    expect(container.textContent).not.toContain("Workflow run is loading…");
    expect(container.textContent).not.toContain(
      "No output captured for this run",
    );
  });
});

describe("RunView human-interaction banner", () => {
  function seedPausedOnHumanInteraction(
    humanInteractionStatus: Status = Status.Running,
  ) {
    mocks.timeline = [
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_nav",
          workflow_run_id: "wr_1",
          block_type: "navigation",
          label: "open_login",
          status: Status.Completed,
          created_at: "2026-06-10T00:00:00Z",
        }),
      ),
      buildBlockItem(
        buildBlock({
          workflow_run_block_id: "wrb_hi",
          workflow_run_id: "wr_1",
          block_type: "human_interaction",
          label: "manual_login",
          status: humanInteractionStatus,
          instructions: "Sign in to the portal manually.",
          positive_descriptor: "Login complete",
          negative_descriptor: "Cancel",
          created_at: "2026-06-10T00:00:20Z",
        }),
      ),
    ];
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Paused,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
  }

  test("a run paused on a human-interaction block shows its actions once, in the pane banner, whichever block is selected", () => {
    seedPausedOnHumanInteraction();
    useRunViewStore.getState().pinFrame("wrb_nav");
    const { container } = renderRunView();
    const scope = within(container);

    const banner = scope.getByRole("region", { name: "Action needed" });
    expect(
      within(banner).getByRole("button", { name: "Login complete" }),
    ).toBeTruthy();
    expect(within(banner).getByRole("button", { name: "Cancel" })).toBeTruthy();
    // The block detail panel no longer carries its own copy.
    expect(
      scope.getAllByRole("button", { name: "Login complete" }),
    ).toHaveLength(1);
  });

  test("the banner stays up outside the Timeline view", () => {
    seedPausedOnHumanInteraction();
    for (const view of ["inputs", "results"]) {
      const { container, unmount } = renderRunView({}, `/?view=${view}`);

      expect(useRunPaneViewStore.getState().view).toBe(view);
      expect(
        within(container).getByRole("region", { name: "Action needed" }),
      ).toBeTruthy();
      unmount();
    }
  });

  test("a resolved human-interaction block shows no banner while the run is paused elsewhere", () => {
    seedPausedOnHumanInteraction(Status.Completed);
    const { container } = renderRunView();

    expect(
      within(container).queryByRole("region", { name: "Action needed" }),
    ).toBeNull();
  });

  test("a running run shows no banner", () => {
    seedPausedOnHumanInteraction();
    mocks.workflowRun = {
      workflow_run_id: "wr_1",
      status: Status.Running,
      workflow: {
        workflow_definition: { blocks: [], finally_block_label: null },
      },
    };
    const { container } = renderRunView();

    expect(
      within(container).queryByRole("region", { name: "Action needed" }),
    ).toBeNull();
  });
});
