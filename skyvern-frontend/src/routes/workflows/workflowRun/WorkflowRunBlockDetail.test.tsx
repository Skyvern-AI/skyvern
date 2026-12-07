// @vitest-environment jsdom

import CloudContext from "@/store/CloudContext";

const { getSpy, runQuerySpy, refetchRun, mockedRun } = vi.hoisted(() => ({
  getSpy: vi.fn(),
  runQuerySpy: vi.fn(),
  refetchRun: vi.fn(),
  mockedRun: { current: null as unknown },
}));

vi.mock("@/api/AxiosClient", () => ({
  getClient: async () => ({ get: getSpy }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("../hooks/useWorkflowRunWithWorkflowQuery", () => ({
  useWorkflowRunWithWorkflowQuery: (options?: { workflowRunId?: string }) => {
    runQuerySpy(options);
    return { data: mockedRun.current, refetch: refetchRun };
  },
}));
vi.mock("@/routes/workflows/components/CodeEditor", () => ({
  CodeEditor: ({ value }: { value: string }) => (
    <pre data-testid="code-editor">{value}</pre>
  ),
}));
vi.mock("../hooks/useWorkflowRunTimelineQuery", () => ({
  useWorkflowRunTimelineQuery: () => ({ data: [], isLoading: false }),
}));
vi.mock("../hooks/useRunHealEpisodesQuery", () => ({
  useRunHealEpisodesQuery: () => ({
    data: {
      episodes: [],
      summary: {
        blocks_healed: 0,
        blocks_outcome_risk: [],
        blocks_with_heal_attempt: 0,
      },
    },
  }),
}));

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ActionTypes,
  ArtifactType,
  Status,
  type ActionsApiResponse,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineBlockItem,
} from "../types/workflowRunTypes";
import { WorkflowRunBlockDetail } from "./WorkflowRunBlockDetail";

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

function buildBlockItem(block: WorkflowRunBlock): WorkflowRunTimelineBlockItem {
  return {
    type: "block",
    block,
    children: [],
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
    action_type: ActionTypes.NullAction,
    status: Status.Completed,
    task_id: "tsk_code",
    step_id: null,
    step_order: 0,
    action_order: 0,
    reasoning: "Recorded code step",
    description: null,
    intention: null,
    response: null,
    text: null,
    created_by: null,
    confidence_float: null,
    ...overrides,
  };
}

function renderActionDiagnosticsHref(
  activeAction: ActionsApiResponse,
  actions: Array<ActionsApiResponse>,
): string | null {
  const block = buildBlock({
    block_type: "code",
    task_id: "tsk_code",
    actions,
  });

  render(
    <MemoryRouter>
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={activeAction}
        timeline={[buildBlockItem(block)]}
      />
    </MemoryRouter>,
  );

  return screen
    .getByRole("link", {
      name: /diagnostics/i,
    })
    .getAttribute("href");
}

afterEach(() => {
  cleanup();
  getSpy.mockReset();
  runQuerySpy.mockReset();
  refetchRun.mockReset();
  mockedRun.current = null;
});

describe("WorkflowRunBlockDetail router", () => {
  it("renders the extraction detail header for an extraction block but no longer shows the goal/criteria fields", () => {
    const block = buildBlock({
      block_type: "extraction",
      data_extraction_goal: "Pull the price from the page",
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );
    // Header still labels the block type
    expect(screen.getByText("Extraction")).toBeDefined();
    // Goal field is intentionally hidden in the detail body (feedback #4/#6/#9)
    expect(screen.queryByText(/extraction goal/i)).toBeNull();
    expect(screen.queryByText("Pull the price from the page")).toBeNull();
  });

  it("shows the failure_reason once, scoped to the Summary sub-panel", () => {
    const block = buildBlock({
      block_type: "extraction",
      failure_reason: "Could not locate the price element",
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );
    // A failed block opens on Summary and shows the failure exactly once — no
    // longer duplicated between the Summary field and a persistent callout.
    expect(screen.getByText("Failure")).toBeDefined();
    expect(
      screen.getAllByText("Could not locate the price element"),
    ).toHaveLength(1);
    // Switching sub-panels no longer repeats the failure.
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Inputs" }));
    expect(screen.queryByText("Could not locate the price element")).toBeNull();
  });

  it("routes a failed code block screenshot link to that block", async () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_failed",
      block_type: "code",
      error_codes: ["browser_operation_failed"],
      failure_reason: "Browser operation failed.",
    });
    const onViewScreenshot = vi.fn();
    getSpy.mockResolvedValue({
      data: [
        {
          artifact_id: "art_screenshot",
          artifact_type: ArtifactType.ActionScreenshot,
          created_at: "2026-08-27T00:00:00Z",
          modified_at: "2026-08-27T00:00:00Z",
          organization_id: "org_1",
          task_id: "task_1",
          step_id: "step_1",
          uri: "s3://bucket/screenshot.png",
        },
      ],
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <WorkflowRunBlockDetail
          workflowRunId={undefined}
          activeItem={block}
          timeline={[]}
          onViewScreenshot={onViewScreenshot}
        />
      </QueryClientProvider>,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "View block screenshot" }),
    );
    expect(onViewScreenshot).toHaveBeenCalledWith("wrb_failed");
  });

  it("offers no screenshot action when the failed block has no capture", async () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_failed",
      block_type: "code",
      error_codes: ["browser_operation_failed"],
      failure_reason: "Browser operation failed.",
    });
    getSpy.mockResolvedValue({ data: [] });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <WorkflowRunBlockDetail
          workflowRunId={undefined}
          activeItem={block}
          timeline={[]}
          onViewScreenshot={vi.fn()}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(getSpy).toHaveBeenCalled());
    expect(
      screen.queryByRole("button", { name: "View block screenshot" }),
    ).toBeNull();
  });

  it("does not look for a capture when the failure is not about page state", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_failed",
      block_type: "code",
      error_codes: ["sandbox_unavailable"],
      failure_reason: "Sandbox unavailable.",
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <WorkflowRunBlockDetail
          workflowRunId={undefined}
          activeItem={block}
          timeline={[]}
          onViewScreenshot={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(
      screen.queryByRole("button", { name: "View block screenshot" }),
    ).toBeNull();
    expect(getSpy).not.toHaveBeenCalled();
  });

  it("shows a triggered-workflow failure once, not in a separate body section", () => {
    // The backend copies the child failure into both block.failure_reason and
    // block.output.failure_reason, so the Summary callout already covers it.
    const reason = "Triggered workflow execution failed: boom";
    const block = buildBlock({
      block_type: "workflow_trigger",
      failure_reason: reason,
      output: {
        workflow_run_id: "wr_child",
        status: "failed",
        failure_reason: reason,
      },
    });
    render(
      <MemoryRouter>
        <WorkflowRunBlockDetail
          workflowRunId={undefined}
          activeItem={block}
          timeline={[]}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByText(reason)).toHaveLength(1);
    expect(screen.queryByText("Sub-workflow failure")).toBeNull();
  });

  it("renders code block extracted information without the raw output wrapper", () => {
    const block = buildBlock({
      block_type: "code",
      label: "collect_data",
      output: {
        extracted_information: {
          account_status: "active",
          reference_id: "ref_123",
        },
        raw_code_output: "debug payload",
      },
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );

    expect(
      screen.getByRole("tab", { name: "Extracted Information" }),
    ).toBeDefined();
    expect(screen.getByText("account_status")).toBeDefined();
    expect(screen.getByText('"active"')).toBeDefined();
    expect(screen.queryByText("raw_code_output")).toBeNull();
    expect(screen.queryByText('"debug payload"')).toBeNull();
  });

  it("renders a string code block extraction without dropping it", () => {
    const block = buildBlock({
      block_type: "code",
      label: "collect_summary",
      output: {
        extracted_information: "Order #1024 shipped on Tuesday",
      },
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );

    expect(
      screen.getByRole("tab", { name: "Extracted Information" }),
    ).toBeDefined();
    expect(screen.getByText('"Order #1024 shipped on Tuesday"')).toBeDefined();
  });

  it("keeps a null code block extraction visible in the detail panel", () => {
    const block = buildBlock({
      block_type: "code",
      label: "collect_empty",
      output: {
        extracted_information: null,
      },
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );

    const tab = screen.getByRole("tab", { name: "Extracted Information" });
    expect(tab.hasAttribute("disabled")).toBe(false);
    expect(tab.getAttribute("data-state")).toBe("active");
    expect(screen.getByText("null")).toBeDefined();
    expect(screen.queryByText("No block output.")).toBeNull();
  });

  it("renders block inputs and searchable outputs inside the detail panel inspector", () => {
    const block = buildBlock({
      block_type: "http_request",
      label: "fetch_report",
      url: "https://example.test/report",
      output: {
        status_code: 200,
        response_json: {
          result: "low_value",
          nested: { keep: "visible" },
        },
      },
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );

    expect(screen.getByText("output")).toBeDefined();
    expect(screen.getAllByText("status_code").length).toBeGreaterThanOrEqual(1);
    // The field sits behind the explorer's corner toggle.
    fireEvent.click(screen.getAllByRole("button", { name: "Search JSON" })[0]!);
    fireEvent.change(screen.getAllByPlaceholderText("Search JSON")[0]!, {
      target: { value: "low_value" },
    });
    expect(
      screen.getAllByText(
        (_, element) => element?.textContent === '"low_value"',
      ).length,
    ).toBeGreaterThanOrEqual(1);

    fireEvent.click(screen.getByRole("tab", { name: "Inputs" }));
    expect(screen.getByText("URL")).toBeDefined();
    expect(screen.getByText("https://example.test/report")).toBeDefined();
  });

  it("shows a diagnostics link in the inspector for any block with a task id", () => {
    const block = buildBlock({
      block_type: "file_download",
      task_id: "tsk_123",
    });

    render(
      <MemoryRouter>
        <WorkflowRunBlockDetail
          workflowRunId={undefined}
          activeItem={block}
          timeline={[]}
        />
      </MemoryRouter>,
    );

    const diagnosticsLink = screen.getByRole("link", {
      name: /diagnostics/i,
    });
    expect(diagnosticsLink.getAttribute("href")).toBe(
      "/tasks/tsk_123/diagnostics",
    );
  });

  it("opens diagnostics on the selected action step when the detail panel is focused on an action", () => {
    const action = buildAction({
      action_id: "act_code_step",
      step_id: "stp_code_2",
      step_order: 2,
    });

    expect(renderActionDiagnosticsHref(action, [action])).toBe(
      "/tasks/tsk_code/diagnostics?step_id=stp_code_2&step=2",
    );
  });

  it("falls back to a step query when the selected action has no step id", () => {
    const action = buildAction({
      action_id: "act_legacy_step",
      step_order: 2,
    });

    expect(renderActionDiagnosticsHref(action, [action])).toBe(
      "/tasks/tsk_code/diagnostics?step=2",
    );
  });

  it("uses the selected retry's step index as the diagnostics fallback", () => {
    const originalAttempt = buildAction({
      action_id: "act_retry_original",
      status: Status.Failed,
      step_id: "stp_code_order_1_original",
      step_order: 1,
    });
    const selectedRetry = buildAction({
      action_id: "act_retry_selected",
      step_id: "stp_code_order_1_stale",
      step_order: 1,
    });

    expect(
      renderActionDiagnosticsHref(selectedRetry, [
        {
          ...originalAttempt,
          action_id: "act_order_0",
          step_id: "stp_code_order_0",
          step_order: 0,
          status: Status.Completed,
        },
        originalAttempt,
        selectedRetry,
      ]),
    ).toBe("/tasks/tsk_code/diagnostics?step_id=stp_code_order_1_stale&step=2");
  });

  it("does not count non-contiguous actions from the same step as retries", () => {
    const stepZeroStart = buildAction({
      action_id: "act_order_0_start",
      step_id: "stp_code_order_0",
      step_order: 0,
      action_order: 0,
    });
    const stepOneStart = buildAction({
      action_id: "act_order_1_start",
      step_id: "stp_code_order_1",
      step_order: 1,
      action_order: 0,
    });
    const stepZeroFollowUp = buildAction({
      action_id: "act_order_0_follow_up",
      step_id: "stp_code_order_0",
      step_order: 0,
      action_order: 1,
    });
    const selectedAction = buildAction({
      action_id: "act_order_1_selected",
      step_id: "stp_code_order_1",
      step_order: 1,
      action_order: 1,
    });

    expect(
      renderActionDiagnosticsHref(selectedAction, [
        stepZeroStart,
        stepOneStart,
        stepZeroFollowUp,
        selectedAction,
      ]),
    ).toBe("/tasks/tsk_code/diagnostics?step_id=stp_code_order_1&step=1");
  });

  it("ignores later step actions when computing the diagnostics fallback", () => {
    const stepStart = buildAction({
      action_id: "act_step_start",
      step_order: 1,
      action_order: 0,
    });
    const laterStepAction = buildAction({
      action_id: "act_later_step",
      step_order: 2,
      action_order: 0,
    });
    const selectedAction = buildAction({
      action_id: "act_step_selected",
      step_order: 1,
      action_order: 1,
    });

    expect(
      renderActionDiagnosticsHref(selectedAction, [
        buildAction({
          action_id: "act_order_0",
          step_order: 0,
          action_order: 0,
        }),
        stepStart,
        laterStepAction,
        selectedAction,
      ]),
    ).toBe("/tasks/tsk_code/diagnostics?step=1");
  });

  it("uses action ordering for fallback when only one same-step action has a step id", () => {
    const stepStart = buildAction({
      action_id: "act_modern_step_start",
      step_id: "stp_code_order_1",
      step_order: 1,
      action_order: 0,
    });
    const selectedAction = buildAction({
      action_id: "act_legacy_step_selected",
      step_id: null,
      step_order: 1,
      action_order: 1,
    });

    expect(
      renderActionDiagnosticsHref(selectedAction, [
        buildAction({
          action_id: "act_order_0",
          step_order: 0,
          action_order: 0,
        }),
        stepStart,
        selectedAction,
      ]),
    ).toBe("/tasks/tsk_code/diagnostics?step=1");
  });

  it("does not duplicate the timeline with an Actions (N) section", () => {
    const action: ActionsApiResponse = {
      action_id: "act_download",
      action_type: ActionTypes.Click,
      status: Status.Completed,
      task_id: null,
      step_id: null,
      step_order: null,
      action_order: null,
      reasoning: "Click the invoice download link",
      description: null,
      intention: null,
      response: null,
      text: null,
      created_by: null,
      confidence_float: 1,
    };
    const block = buildBlock({
      block_type: "file_download",
      label: "download_invoice",
      actions: [action],
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );

    // The bottom timeline already lists every action; the detail panel must
    // not re-list them under an "Actions (N)" section.
    expect(screen.queryByText(/^Actions \(\d+\)$/)).toBeNull();
    expect(screen.queryByText("Click the invoice download link")).toBeNull();
  });

  it("renders the conditional detail (branch evaluation) for a conditional block", () => {
    const block = buildBlock({
      block_type: "conditional",
      executed_branch_id: "b1",
      output: {
        evaluations: [
          {
            branch_id: "b1",
            branch_index: 0,
            criteria_type: "jinja2_template",
            original_expression: "{{ x == 1 }}",
            rendered_expression: "1 == 1",
            result: true,
            is_matched: true,
            is_default: false,
            next_block_label: "next_block",
            error: null,
          },
        ],
      },
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );
    // The branch evaluations section renders the expression as a code chunk
    expect(screen.getByText("{{ x == 1 }}")).toBeDefined();
  });

  it("renders a for_loop block with no body below the tabs — the iterable lives in Inputs", () => {
    const block = buildBlock({
      block_type: "for_loop",
      loop_values: [{ name: "alpha" }, { name: "beta" }],
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );
    expect(screen.queryByText(/iterable values/i)).toBeNull();
    expect(screen.queryByText(/Current iteration/)).toBeNull();
    // Radix tabs activate on mousedown.
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Inputs" }));
    expect(screen.getAllByText(/Loop values/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Current value/)).toBeNull();
  });

  it("renders the http_request detail (URL) for an http_request block", () => {
    const block = buildBlock({
      block_type: "http_request",
      url: "https://example.test/endpoint",
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );
    expect(screen.getByText("https://example.test/endpoint")).toBeDefined();
  });

  it("renders an empty state when there is no selection and no resolvable target", () => {
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={null}
        timeline={[]}
      />,
    );
    expect(screen.getByText(/no block selected/i)).toBeDefined();
  });

  it("renders the human_interaction detail (instructions + recipients) for a human_interaction block", () => {
    const block = buildBlock({
      block_type: "human_interaction",
      instructions: "Please verify the order total before we ship.",
      subject: "SKY-10066 approval",
      recipients: ["oncall@skyvern.com", "ops@skyvern.com"],
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={block}
        timeline={[]}
      />,
    );
    expect(
      screen.getByText("Please verify the order total before we ship."),
    ).toBeDefined();
    expect(screen.getByText("SKY-10066 approval")).toBeDefined();
    expect(screen.getByText("oncall@skyvern.com")).toBeDefined();
    expect(screen.getByText("ops@skyvern.com")).toBeDefined();
  });

  it("defaults to the running block when no selection but the run has one", () => {
    const running = buildBlock({
      workflow_run_block_id: "wrb_running",
      block_type: "extraction",
      label: "extract_posts",
      data_extraction_goal: "Pull the running goal",
      status: Status.Running,
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem="stream"
        timeline={[buildBlockItem(running)]}
      />,
    );
    // Should render the running extraction's detail header
    expect(screen.getByText("Extraction")).toBeDefined();
    expect(screen.getByText("extract_posts")).toBeDefined();
    // The header's status glyph carries the raw status token as its name.
    expect(screen.getByRole("img", { name: "running" })).toBeDefined();
  });

  it("does not show a redundant Selected action section when a child action is selected", () => {
    const action: ActionsApiResponse = {
      action_id: "act_extract",
      action_type: ActionTypes.extract,
      status: Status.Completed,
      task_id: null,
      step_id: null,
      step_order: null,
      action_order: null,
      reasoning: "Extract the event date from the page",
      description: null,
      intention: null,
      response: null,
      text: null,
      created_by: null,
      confidence_float: 1,
    };
    const block = buildBlock({
      workflow_run_block_id: "wrb_task",
      block_type: "task_v2",
      label: "calendar_lookup",
      actions: [action],
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={action}
        timeline={[buildBlockItem(block)]}
      />,
    );

    // The block header still identifies the resolved block...
    expect(screen.getByText("calendar_lookup")).toBeDefined();
    // ...but the redundant "Selected action" card is gone.
    expect(screen.queryByText("Selected action")).toBeNull();
  });

  it("reflects the selected child action's data in the inspector tabs, not the parent block", () => {
    const action: ActionsApiResponse = {
      action_id: "act_input",
      action_type: ActionTypes.InputText,
      status: Status.Completed,
      task_id: null,
      step_id: null,
      step_order: null,
      action_order: null,
      reasoning: "Input the last name into the search field",
      description: null,
      intention: null,
      response: null,
      text: "McTesterson",
      created_by: null,
      confidence_float: 1,
    };
    const block = buildBlock({
      workflow_run_block_id: "wrb_task",
      block_type: "task_v2",
      label: "registry_search",
      actions: [action],
    });

    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem={action}
        timeline={[buildBlockItem(block)]}
      />,
    );

    // The action's reasoning is surfaced in the inspector (Summary by default).
    expect(
      screen.getByText("Input the last name into the search field"),
    ).toBeDefined();
    // Its input value shows under Inputs — the child action, not the block.
    // Radix Tabs activates on mousedown, not a bare click event.
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Inputs" }));
    expect(screen.getByText("McTesterson")).toBeDefined();
  });

  it("ignores a stale activeIteration when falling back via 'stream'", () => {
    // A prior selection set ?iteration=2; the user then jumped to Live so
    // activeItem became 'stream' and the resolved block is a loop unrelated
    // to that prior selection. The header must not show "Iteration 3".
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop_running",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: ["alpha", "beta", "gamma"],
      current_index: 0,
      current_value: "alpha",
      status: Status.Running,
    });
    render(
      <WorkflowRunBlockDetail
        workflowRunId={undefined}
        activeItem="stream"
        activeIteration={2}
        timeline={[buildBlockItem(loop)]}
      />,
    );
    // Loop's own current_index=0 means the chip should say "Iteration 1",
    // not "Iteration 3" from the stale URL hint.
    expect(screen.queryByText(/Iteration 3/)).toBeNull();
    expect(screen.getByText(/Iteration 1/)).toBeDefined();
  });
});

describe("WorkflowRunBlockDetail cold-start skeleton", () => {
  it("renders the header skeleton and an empty body while the timeline query is loading", async () => {
    vi.resetModules();
    vi.doMock("../hooks/useWorkflowRunWithWorkflowQuery", () => ({
      useWorkflowRunWithWorkflowQuery: () => ({ data: null }),
    }));
    vi.doMock("../hooks/useWorkflowRunTimelineQuery", () => ({
      useWorkflowRunTimelineQuery: () => ({
        data: undefined,
        isLoading: false,
      }),
    }));
    const { WorkflowRunBlockDetail: ReloadedBlockDetail } =
      await import("./WorkflowRunBlockDetail");
    const { container } = render(
      <ReloadedBlockDetail
        workflowRunId={undefined}
        activeItem={null}
        timeline={[]}
        timelineReady={false}
      />,
    );
    // No real block detail strings (block-type label, status, etc.) should
    // appear yet — only skeleton elements.
    expect(screen.queryByText(/no block selected/i)).toBeNull();
    expect(screen.queryByText(/iteration/i)).toBeNull();
    // The skeleton uses the shared Skeleton component which carries a
    // `bg-slate` style; pick out at least one such placeholder block.
    const skeletons = container.querySelectorAll('[class*="animate-pulse"]');
    expect(skeletons.length).toBeGreaterThan(0);
    vi.doUnmock("../hooks/useWorkflowRunTimelineQuery");
  });
});

describe("WorkflowRunBlockDetail run resolution", () => {
  function renderWithRunId(
    workflowRunId: string | undefined,
    block = buildBlock(),
  ) {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <CloudContext.Provider value={true}>
          <WorkflowRunBlockDetail
            workflowRunId={workflowRunId}
            activeItem={block}
            timeline={[]}
            showDownloadedFiles
          />
        </CloudContext.Provider>
      </QueryClientProvider>,
    );
  }

  const oldUrl = new URL(
    "/v1/artifacts/s3-download-old/content?expiry=1",
    window.location.origin,
  ).href;
  const legacyUrl =
    "https://fixture.s3.amazonaws.com/downloads/report.pdf?X-Amz-Signature=fixture";
  const freshLegacy = legacyUrl.replace("Signature=fixture", "Signature=fresh");
  const mappedUrl =
    "https://api.test/v1/artifacts/a_1/content?expiry=4102444800&kid=k&sig=fixture";
  const expiredRegisteredUrl = mappedUrl.replace(
    "expiry=4102444800",
    "expiry=1",
  );
  const landingUrl = new URL(
    "/v1/artifacts/s3-download-new/content?expiry=4102444800",
    window.location.origin,
  ).href;
  const currentUrl = landingUrl + "#current";
  const refreshedUrl = landingUrl + "#refreshed";
  const fileIdentity = {
    filename: "report.pdf",
    checksum: "fixture-hash",
    file_size: 10,
  };
  const currentFile = { ...fileIdentity, url: currentUrl };
  const refreshedFile = { ...fileIdentity, url: refreshedUrl };
  const expiredMatch = {
    ...fileIdentity,
    url: new URL(
      "/v1/artifacts/s3-download-cached/content?expiry=1&kid=cached-key&sig=fixture",
      window.location.origin,
    ).href,
  };
  const cachedToken = { id: "s3-download-cached", kid: "cached-key" };
  const legacyWithExpiredMatch = {
    saved: legacyUrl,
    initial: [expiredMatch],
    href: legacyUrl,
    click: {},
    native: false,
    destination: refreshedUrl,
  };
  const current = [currentFile];
  const refreshed = [refreshedFile];
  const empty: typeof current = [];

  it.each([
    {
      name: "mixed-version legacy path with a fresh signature",
      saved: legacyUrl,
      initial: [{ ...fileIdentity, url: freshLegacy }],
      href: freshLegacy,
      urlOnly: true,
    },
    {
      name: "server-resolved historical URL-only output",
      saved: mappedUrl,
      initial: empty,
      href: mappedUrl,
      urlOnly: true,
    },
    {
      name: "mixed-version legacy URL with a unique API identity",
      saved: legacyUrl,
      initial: [{ ...fileIdentity, url: mappedUrl }],
      href: mappedUrl,
    },
    {
      name: "legacy URL remints its expired registered API match on click",
      saved: legacyUrl,
      initial: [{ ...fileIdentity, url: expiredRegisteredUrl }],
      href: expiredRegisteredUrl,
      click: {},
      native: false,
      destination: refreshedUrl,
      mintArtifactId: "a_1",
    },
    {
      ...legacyWithExpiredMatch,
      name: "legacy URL refetches a fresh link for its expired API match",
      next: refreshed,
    },
    {
      ...legacyWithExpiredMatch,
      name: "legacy URL renews its expired API match after a null listing",
      next: null,
      renewFromToken: cachedToken,
    },
    {
      ...legacyWithExpiredMatch,
      name: "legacy URL renews its expired API match after a partial listing",
      next: [{ ...currentFile, checksum: "other-hash" }],
      renewFromToken: cachedToken,
    },
    {
      name: "legacy URL with ambiguous API matches keeps native navigation",
      saved: legacyUrl,
      initial: [expiredMatch, currentFile],
      href: legacyUrl,
      click: {},
      native: true,
    },
    {
      name: "withheld block URL stays unlinked despite cached API metadata",
      saved: null,
      initial: [expiredMatch],
      href: null,
    },
    {
      name: "expired URL-only fallback resolved through its exact token",
      saved: oldUrl + "&kid=k",
      initial: empty,
      href: null,
      urlOnly: true,
      click: {},
      native: true,
      refreshButton: true,
      destination: refreshedUrl,
      renewFromToken: { id: "s3-download-old", kid: "k" },
    },
    {
      name: "new nonce refresh",
      saved: oldUrl,
      initial: current,
      next: refreshed,
      href: currentUrl,
      click: {},
      native: false,
      destination: refreshedUrl,
    },
    {
      name: "expired cached URL refresh",
      saved: oldUrl,
      initial: [{ ...currentFile, url: currentUrl.replace("4102444800", "1") }],
      next: refreshed,
      href: null,
      click: {},
      native: true,
      destination: refreshedUrl,
      refreshButton: true,
    },
    {
      name: "new nonce with Cmd-click",
      saved: oldUrl,
      initial: current,
      next: refreshed,
      href: currentUrl,
      click: { metaKey: true },
      native: true,
    },
    {
      name: "new nonce with Ctrl-click",
      saved: oldUrl,
      initial: current,
      next: refreshed,
      href: currentUrl,
      click: { ctrlKey: true },
      native: true,
    },
    {
      name: "unmatched valid legacy URL during a partial listing",
      saved: legacyUrl,
      initial: [{ ...fileIdentity, url: currentUrl }],
      href: legacyUrl,
      urlOnly: true,
    },
    {
      name: "mismatched identity",
      saved: oldUrl,
      initial: [{ ...currentFile, checksum: "other-hash" }],
      next: empty,
      href: null,
      refreshButton: true,
    },
    {
      name: "ambiguous identity",
      saved: oldUrl,
      initial: [currentFile, refreshedFile],
      next: empty,
      href: null,
      refreshButton: true,
    },
    {
      name: "preserves a usable URL on an empty refresh",
      saved: oldUrl,
      initial: current,
      next: empty,
      href: currentUrl,
      click: {},
      native: false,
      destination: currentUrl,
    },
    {
      name: "preserves a usable URL on a null refresh",
      saved: oldUrl,
      initial: current,
      next: null,
      href: currentUrl,
      click: {},
      native: false,
      destination: currentUrl,
    },
  ])(
    "handles $name in step downloads",
    async ({
      saved,
      initial,
      next = empty,
      href,
      click,
      native,
      destination,
      refreshButton,
      urlOnly,
      renewFromToken,
      mintArtifactId,
    }) => {
      mockedRun.current = {
        workflow_run_id: "wr_stated",
        status: Status.Completed,
        downloaded_file_urls: initial.map((file) => file.url),
        downloaded_files: initial,
      };
      refetchRun.mockResolvedValue({
        isError: false,
        data: { downloaded_files: next },
      });

      const initialUrl = window.location.href;
      if (mintArtifactId) {
        getSpy.mockImplementation(async (path: string) =>
          path === `/artifacts/${mintArtifactId}/signed-url`
            ? { data: { signed_url: refreshedUrl } }
            : { data: [] },
        );
      }
      if (renewFromToken) {
        getSpy.mockImplementation(
          async (
            path: string,
            options?: { params?: Record<string, string> },
          ) => {
            if (
              path === `/artifacts/${renewFromToken.id}/signed-url` &&
              options?.params?.kid === renewFromToken.kid &&
              options.params.workflow_run_block_id ===
                buildBlock().workflow_run_block_id
            ) {
              return { data: { signed_url: refreshedUrl } };
            }
            return { data: [] };
          },
        );
      }
      // jsdom supports fragment navigation, so stage the fresh path to observe which URL is used.
      window.history.replaceState(null, "", landingUrl);
      try {
        renderWithRunId(
          "wr_stated",
          buildBlock({
            output: {
              downloaded_file_urls: [saved],
              ...(urlOnly
                ? { files: [{ filename: "report.pdf", url: saved }] }
                : { downloaded_files: [{ ...fileIdentity, url: saved }] }),
            },
          }),
        );
        const link = screen.queryByRole("link", { name: "report.pdf" });
        if (saved === null) {
          expect(
            screen.queryByRole("button", {
              name: "Refresh download for report.pdf",
            }),
          ).toBeNull();
        }
        const control = refreshButton
          ? screen.getByRole("button", {
              name: "Refresh download for report.pdf",
            })
          : link;
        if (control && click) {
          expect(fireEvent.click(control, click)).toBe(native);
        }
        if (destination) {
          await waitFor(() => expect(window.location.href).toBe(destination));
        }
        expect(link?.getAttribute("href") ?? null).toBe(href);
        if (mintArtifactId) {
          expect(getSpy).toHaveBeenCalledWith(
            `/artifacts/${mintArtifactId}/signed-url`,
          );
          expect(refetchRun).not.toHaveBeenCalled();
        }
        expect(screen.queryByText(/no longer available/)).toBeNull();
      } finally {
        window.history.replaceState(null, "", initialUrl);
      }
    },
  );

  it.each(["wr_stated", undefined])(
    "uses only the caller's run scope %s",
    (workflowRunId) => {
      renderWithRunId(workflowRunId);

      expect(runQuerySpy).toHaveBeenCalled();
      for (const [options] of runQuerySpy.mock.calls) {
        expect(options).toEqual({ workflowRunId });
      }
    },
  );
});

describe("WorkflowRunBlockDetail code block", () => {
  const capMarker = {
    truncated: true,
    reason: "exceeded_max_run_response_value_size",
    original_size_bytes: 3_000_000,
    limit_bytes: 2_097_152,
  };

  beforeEach(() => {
    mockedRun.current = {
      workflow_run_id: "wr_code",
      status: Status.Completed,
      parameters: { region: "west" },
      workflow: {
        workflow_definition: {
          parameters: [
            { parameter_type: "workflow", key: "region" },
            { parameter_type: "output", key: "Fetch_Rows_output" },
          ],
          blocks: [
            { block_type: "http_request", label: "Fetch_Rows" },
            { block_type: "text_prompt", label: "Summarize" },
            {
              block_type: "code",
              label: "Filter_Rows",
              code: "rows = {{ Fetch_Rows_output }}\nsummary = {{ Summarize }}\nkeep = {{ Not_A_Block }}",
              parameters: [{ parameter_type: "workflow", key: "region" }],
              prompt: "Keep the rows due this week",
              steps: [],
            },
          ],
        },
      },
    } as unknown as WorkflowRunStatusApiResponseWithWorkflow;
  });

  function renderCodeBlock(
    selected: WorkflowRunBlock,
    others: Array<WorkflowRunBlock>,
  ) {
    render(
      <WorkflowRunBlockDetail
        workflowRunId="wr_code"
        activeItem={selected}
        timeline={[selected, ...others].map(buildBlockItem)}
      />,
    );
  }

  function codeRun(id: string, createdAt: string) {
    return buildBlock({
      workflow_run_block_id: id,
      block_type: "code",
      label: "Filter_Rows",
      created_at: createdAt,
    });
  }

  function upstreamValue(name: string) {
    const list = screen.getByRole("list", {
      name: "Upstream outputs before this execution",
    });
    const item = Array.from(list.children).find(
      (child) => child.firstElementChild?.textContent === name,
    );
    return item?.textContent ?? "";
  }

  it("shows the run's code, its inputs with values, and what it uses", () => {
    renderCodeBlock(codeRun("wrb_filter", "2026-01-01T00:00:02Z"), [
      buildBlock({
        workflow_run_block_id: "wrb_fetch",
        label: "Fetch_Rows",
        created_at: "2026-01-01T00:00:01Z",
        output: { rows: [{ id: 1 }] },
      }),
    ]);

    expect(screen.getByText("Keep the rows due this week")).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: "Code" }));
    expect(screen.getByTestId("code-editor").textContent).toContain(
      "{{ Fetch_Rows_output }}",
    );
    const uses = screen.getByRole("list", { name: "Names this code reads" });
    expect(
      Array.from(uses.children).map((item) => [
        item.firstElementChild?.textContent,
        item.getAttribute("data-kind"),
      ]),
    ).toEqual([
      ["region", "input"],
      ["Fetch_Rows_output", "block"],
      ["Summarize", "block"],
      ["Not_A_Block", "neither"],
    ]);
    expect(uses.children[0]!.textContent).toContain('"west"');
    expect(upstreamValue("Fetch_Rows_output")).toContain('"id": 1');
    expect(upstreamValue("Summarize")).toContain("not available for this run");
  });

  it("never shows the selected execution's own output or a later one", () => {
    renderCodeBlock(codeRun("wrb_filter_1", "2026-01-01T00:00:02Z"), [
      buildBlock({
        workflow_run_block_id: "wrb_fetch_0",
        label: "Fetch_Rows",
        created_at: "2026-01-01T00:00:01Z",
        output: { batch: "first" },
      }),
      buildBlock({
        workflow_run_block_id: "wrb_fetch_1",
        label: "Fetch_Rows",
        created_at: "2026-01-01T00:00:03Z",
        output: { batch: "second" },
      }),
      buildBlock({
        workflow_run_block_id: "wrb_summary_later",
        label: "Summarize",
        created_at: "2026-01-01T00:00:04Z",
        output: { extracted_information: "later" },
      }),
    ]);

    expect(upstreamValue("Fetch_Rows_output")).toContain('"first"');
    expect(upstreamValue("Fetch_Rows_output")).not.toContain('"second"');
    expect(upstreamValue("Summarize")).toContain("not available for this run");
  });

  it("adds output for a bare label read, as the run context does", () => {
    renderCodeBlock(codeRun("wrb_filter", "2026-01-01T00:00:02Z"), [
      buildBlock({
        workflow_run_block_id: "wrb_summary",
        label: "Summarize",
        created_at: "2026-01-01T00:00:01Z",
        output: { extracted_information: { total: 3 } },
      }),
    ]);

    expect(upstreamValue("Summarize")).toMatch(
      /"extracted_information"[\s\S]*"output": \{\s*"total": 3/,
    );
  });

  it("labels an upstream output the run capped", () => {
    renderCodeBlock(codeRun("wrb_filter", "2026-01-01T00:00:02Z"), [
      buildBlock({
        workflow_run_block_id: "wrb_fetch",
        label: "Fetch_Rows",
        created_at: "2026-01-01T00:00:01Z",
        output: { rows: [{ id: 1 }, capMarker], count: 2 },
      }),
    ]);

    expect(upstreamValue("Fetch_Rows_output")).toContain("Capped by the run");
    expect(upstreamValue("Fetch_Rows_output")).toContain('"count": 2');
  });

  it("falls back to the generic detail when the run's definition has no such code block", () => {
    renderCodeBlock(
      buildBlock({
        workflow_run_block_id: "wrb_renamed",
        block_type: "code",
        label: "Renamed_Block",
      }),
      [],
    );

    expect(screen.queryByTestId("code-editor")).toBeNull();
    expect(
      screen.queryByRole("list", { name: "Names this code reads" }),
    ).toBeNull();
  });
});
