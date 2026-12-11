// @vitest-environment jsdom

vi.mock("@/api/AxiosClient", () => ({ getClient: vi.fn() }));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));
vi.mock("@/hooks/useIntegrationCatalogQuery", () => ({
  useIntegrationCatalogQuery: () => ({
    data: [
      {
        id: "google_drive",
        name: "Google Drive",
        actions: [
          {
            id: "create_folder",
            name: "Create subfolder",
            outputs: {
              properties: {
                id: { title: "Folder ID" },
                web_view_link: { title: "Folder link" },
              },
            },
          },
          {
            id: "upload_files",
            name: "Upload files",
            outputs: { type: "array", title: "Uploaded file links" },
          },
          {
            id: "download_files",
            name: "Save website downloads to Drive",
            outputs: {
              properties: {
                downloaded_file_urls: {
                  type: "array",
                  title: "Downloaded file links",
                },
              },
            },
          },
        ],
      },
      {
        id: "google_sheets",
        name: "Google Sheets",
        actions: [
          {
            id: "read_rows",
            name: "Read rows",
            outputs: { properties: { range: { title: "Range" } } },
          },
          {
            id: "write_rows",
            name: "Write rows",
            outputs: {
              properties: { rows_written: { title: "Rows written" } },
            },
          },
        ],
      },
      {
        id: "gmail",
        name: "Gmail",
        actions: [
          {
            id: "send_email",
            name: "Send email",
            outputs: {
              properties: {
                success: { title: "Sent" },
                provider_message_id: { title: "Message ID" },
              },
            },
          },
          {
            id: "read_inbox",
            name: "Read inbox",
            outputs: {
              properties: {
                emails: { type: "array", title: "Emails" },
                matched_count: { type: "integer", title: "Matched count" },
              },
            },
          },
          { id: "label_email", name: "Label email" },
          { id: "archive_email", name: "Archive email" },
          { id: "move_email", name: "Move email" },
          { id: "mark_email_read", name: "Mark email read" },
        ],
      },
      {
        id: "outlook",
        name: "Outlook",
        actions: [{ id: "read_inbox", name: "Read inbox" }],
      },
    ],
  }),
}));
vi.mock("../hooks/useWorkflowRunWithWorkflowQuery", () => ({
  useWorkflowRunWithWorkflowQuery: () => ({
    data: {
      workflow: {
        workflow_definition: {
          blocks: [
            {
              block_type: "for_loop",
              label: "loop",
              loop_blocks: [
                {
                  block_type: "integration_action",
                  label: "new_folder",
                  integration_id: "google_drive",
                  action_id: "create_folder",
                },
                { block_type: "google_sheets_read", label: "read" },
                { block_type: "google_sheets_write", label: "write" },
                {
                  block_type: "file_upload",
                  label: "upload",
                  storage_type: "google_drive",
                },
                {
                  block_type: "file_download",
                  label: "download",
                  download_target: "google_drive",
                },
                {
                  block_type: "file_upload",
                  label: "s3_upload",
                  storage_type: "s3",
                },
                {
                  block_type: "file_download",
                  label: "s3_download",
                  download_target: "s3",
                },
                {
                  block_type: "send_email",
                  label: "gmail_native",
                  transport: "gmail",
                  credential_source: "native",
                },
                {
                  block_type: "send_email",
                  label: "gmail_connected",
                  transport: "gmail",
                  credential_source: "nango",
                },
                { block_type: "send_email", label: "smtp", transport: "smtp" },
                {
                  block_type: "email_inbox",
                  label: "inbox_native",
                  email_client: "gmail",
                  credential_source: "native",
                },
                {
                  block_type: "email_inbox",
                  label: "inbox_connected",
                  email_client: "gmail",
                  credential_source: "nango",
                  message_id: "message-1",
                },
                {
                  block_type: "email_inbox",
                  label: "outlook_connected",
                  email_client: "outlook",
                  credential_source: "nango",
                },
                {
                  block_type: "email_inbox",
                  label: "label",
                  email_client: "gmail",
                  credential_source: "nango",
                  organize_action: "label",
                },
                {
                  block_type: "email_inbox",
                  label: "archive",
                  email_client: "gmail",
                  credential_source: "nango",
                  organize_action: "archive",
                },
                {
                  block_type: "email_inbox",
                  label: "move",
                  email_client: "gmail",
                  credential_source: "nango",
                  organize_action: "move",
                },
                {
                  block_type: "email_inbox",
                  label: "mark_read",
                  email_client: "gmail",
                  credential_source: "nango",
                  organize_action: "mark_read",
                },
              ],
            },
          ],
        },
      },
    },
  }),
}));

import {
  CheckCircledIcon,
  CrossCircledIcon,
  MinusCircledIcon,
} from "@radix-ui/react-icons";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { type ActionsApiResponse, ActionTypes, Status } from "@/api/types";
import { TerminatedIcon, terminatedTone } from "@/components/terminatedVisual";
import { useRunViewStore } from "@/store/RunViewStore";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineBlockItem as TimelineBlockItem,
  WorkflowRunTimelineItem,
} from "../types/workflowRunTypes";
import type { CodeBlockStep } from "../types/workflowTypes";
import {
  TIMELINE_DESCRIPTOR_SEPARATOR,
  StatusDot,
  WorkflowRunTimelineBlockItem,
} from "./WorkflowRunTimelineBlockItem";
import { TimelineRevealSelectionContext } from "./timelineRevealContext";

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

function expandAllRows() {
  for (let pass = 0; pass < 10; pass += 1) {
    const collapsed = screen.queryAllByRole("button", { expanded: false });
    if (collapsed.length === 0) return;
    collapsed.forEach((button) => fireEvent.click(button));
  }
}

function expectNoPillChrome(element: HTMLElement) {
  expect(element.className).not.toMatch(
    /\b(?:rounded|border(?:-\S+)?|bg-\S+|p[xy]-\S+)\b/,
  );
}

function expectRowSummary(name: string, descriptor: string) {
  const row = screen.getByRole("button", { pressed: true });
  expect(row.textContent).toContain(
    `${name}${TIMELINE_DESCRIPTOR_SEPARATOR} ${descriptor}`,
  );
  return row;
}

function standaloneIconInnerHTML(icon: ReactElement): string {
  const { container } = render(icon);
  const renderedIcon = container.querySelector("svg");
  if (renderedIcon === null) {
    throw new Error("Expected the standalone icon to render an element");
  }
  return renderedIcon.innerHTML;
}

function expectedStatusIconInnerHTML(status: Status): string {
  switch (status) {
    case Status.Completed:
      return standaloneIconInnerHTML(<CheckCircledIcon />);
    case Status.Skipped:
      return standaloneIconInnerHTML(<MinusCircledIcon />);
    case Status.Failed:
      return standaloneIconInnerHTML(<CrossCircledIcon />);
    case Status.Terminated:
      return standaloneIconInnerHTML(<TerminatedIcon />);
    default:
      throw new Error(`No expected icon configured for ${status}`);
  }
}

const statusDotCases: Array<[Status | null, boolean]> = [
  ...Object.values(Status).flatMap(
    (status) =>
      [
        [status, true],
        [status, false],
      ] as Array<[Status, boolean]>,
  ),
  [null, true],
  [null, false],
];

afterEach(() => {
  cleanup();
  useRunViewStore.getState().reset();
});

describe("WorkflowRunTimelineBlockItem", () => {
  it.each(statusDotCases)(
    "renders a labeled status glyph for %s when finalized=%s",
    (status, isFinalized) => {
      render(<StatusDot status={status} isFinalized={isFinalized} />);

      const expectedTitle = status
        ? status.replace("_", " ")
        : isFinalized
          ? "did not execute"
          : "not started";
      const wrapper = screen.getByTitle(expectedTitle);
      expect(wrapper.getAttribute("role")).toBe("img");
      expect(wrapper.getAttribute("aria-label")).toBe(expectedTitle);
      const glyph = wrapper.firstElementChild;
      expect(glyph).not.toBeNull();

      if (glyph === null) {
        return;
      }

      if (status === Status.Completed) {
        expect(glyph.getAttribute("class")).toContain("text-success");
      }
      if (status === Status.Skipped) {
        expect(glyph.tagName).toBe("svg");
        expect(glyph.getAttribute("class")).toContain("text-muted-foreground");
      }
      if (status === Status.Failed) {
        expect(glyph.getAttribute("class")).toContain("text-destructive");
      }
      if (status === Status.Terminated) {
        expect(glyph.getAttribute("class")).toContain(terminatedTone);
      }
      if (
        status === Status.Completed ||
        status === Status.Skipped ||
        status === Status.Failed ||
        status === Status.Terminated
      ) {
        expect(glyph.innerHTML).toBe(expectedStatusIconInnerHTML(status));
      }
      if (
        status === null ||
        status === Status.Created ||
        status === Status.Queued ||
        status === Status.Paused ||
        (status === Status.Running && isFinalized)
      ) {
        expect(glyph.tagName).toBe("DIV");
        expect(glyph.getAttribute("class")).toContain("bg-muted-foreground");
        expect(glyph.getAttribute("class")).toContain("dark:bg-slate-600");
      }
    },
  );

  it("labels skipped and completed action rows with distinct glyphs", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_status_actions",
      block_type: "login",
      label: "Sign in",
      status: Status.Created,
      actions: [
        {
          action_id: "act_skipped",
          action_type: ActionTypes.Click,
          status: Status.Skipped,
          reasoning: "Skip the already-completed action",
          created_by: null,
          confidence_float: null,
        },
        {
          action_id: "act_completed",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: "Click the sign-in button",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    const skippedWrapper = screen.getByTitle("skipped");
    expect(screen.getByTitle("completed")).toBeDefined();
    expect(
      skippedWrapper.firstElementChild?.getAttribute("class"),
    ).not.toContain("text-success");
  });

  it("highlights the block row when activeItem matches the block id", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_active",
      block_type: "http_request",
      label: "fetch_token",
    });
    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    // The row's body button reports the active state via aria-pressed
    const rowButton = screen.getByRole("button", { name: /fetch_token/i });
    expect(rowButton.getAttribute("aria-pressed")).toBe("true");
  });

  it("renders a fixed row anatomy without a redundant block type label", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_active",
      block_type: "conditional",
      label: "block_5",
      description: "Planning to branch based on {{bulk_download}} condition.",
      actions: [
        { action_id: "act_1" },
        { action_id: "act_2" },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        blockOrder={new Map([[block.workflow_run_block_id, 5]])}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.getByText("#5")).toBeDefined();
    expect(within(container).queryByText("Condition")).toBeNull();
    expect(
      within(container).getByRole("button", { name: /Conditional/ }),
    ).toBeDefined();
    expect(screen.getByText("block_5")).toBeDefined();
    expect(
      screen.getByText(
        /Planning to branch based on {{bulk_download}} condition\./,
      ),
    ).toBeDefined();
    expect(screen.getByText("2 actions")).toBeDefined();
  });

  it("omits the action count badge when a block has no actions", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_no_actions",
      block_type: "http_request",
      label: "fetch_token",
      actions: [],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.queryByText("0 actions")).toBeNull();
  });

  it("flags a completed conditional that routed on an evaluation error, and only that one", () => {
    const error =
      "Workflow branch evaluation context is too large to process safely. Reduce the workflow input or prior block output size, then retry.";
    const promptBranch = {
      branch_id: "b_prompt",
      branch_index: 0,
      criteria_type: "prompt",
      original_expression: "user selected premium plan",
      result: false,
      is_matched: false,
      is_default: false,
      next_block_label: "premium",
      error: null,
    };
    const defaultBranch = {
      branch_id: "b_default",
      branch_index: 1,
      criteria_type: null,
      original_expression: null,
      rendered_expression: null,
      result: null,
      is_matched: true,
      is_default: true,
      next_block_label: "fallback_block",
      error: null,
    };
    const evaluated = buildBlock({
      workflow_run_block_id: "wrb_cond",
      block_type: "conditional",
      label: "check_plan",
      status: Status.Completed,
      executed_branch_id: "b_default",
      executed_branch_next_block: "fallback_block",
      output: {
        branch_taken: "fallback_block",
        evaluations: [promptBranch, defaultBranch],
      },
    });
    const errored = buildBlock({
      ...evaluated,
      output: {
        branch_taken: "fallback_block",
        evaluations: [{ ...promptBranch, result: null, error }, defaultBranch],
        evaluation_error: error,
      },
    });
    const renderRow = (block: WorkflowRunBlock) => (
      <WorkflowRunTimelineBlockItem
        activeItem={null}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />
    );

    const { rerender } = render(renderRow(evaluated));
    expect(screen.queryByText("evaluation error")).toBeNull();

    rerender(renderRow(errored));
    const flag = screen.getByText("evaluation error");
    expect(flag.getAttribute("title")).toContain(error);
    // The block still reports completed; the flag sits beside that status.
    expect(screen.getByRole("img", { name: "completed" })).toBeDefined();
  });

  it("renders action rows under a code block and lets the user select an action", () => {
    const onActionClick = vi.fn();
    const block = buildBlock({
      workflow_run_block_id: "wrb_action_block",
      block_type: "code",
      label: "Open account page",
      actions: [
        {
          action_id: "act_second",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: "Click the account menu",
          created_by: null,
          confidence_float: null,
        },
        {
          action_id: "act_first",
          action_type: ActionTypes.extract,
          status: Status.Completed,
          reasoning: "Extract the calendar event date from the page",
          created_by: null,
          confidence_float: 1,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={onActionClick}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    const firstAction = screen.getByText(
      /Extract the calendar event date from the page/,
    );
    const secondAction = screen.getByText(/Click the account menu/);
    const actionType = within(container).getByText("Extract Data");
    expect(actionType.className).toContain("sr-only");
    expect(screen.queryByText("100%")).toBeNull();
    expect(
      firstAction.compareDocumentPosition(secondAction) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /#1/i }));

    expect(onActionClick).toHaveBeenCalledWith({
      block,
      action: expect.objectContaining({ action_id: "act_first" }),
    });
  });

  it("renders child blocks and action rows under a non-code container block", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_container_with_actions",
      block_type: "conditional",
      label: "Validate report",
      actions: [
        {
          action_id: "act_extract",
          action_type: ActionTypes.extract,
          status: Status.Completed,
          reasoning: "Extract the condition result from the page",
          created_by: null,
          confidence_float: 1,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const child = buildBlock({
      workflow_run_block_id: "wrb_child",
      block_type: "text_prompt",
      label: "Next step",
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[buildBlockItem(child)]}
        onActionClick={vi.fn()}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("Next step")).toBeDefined();
    expect(
      screen.getByText(/Extract the condition result from the page/),
    ).toBeDefined();
  });

  it("renders action rows under a non-code leaf block and lets the user select an action", () => {
    const onActionClick = vi.fn();
    const block = buildBlock({
      workflow_run_block_id: "wrb_login_actions",
      block_type: "login",
      label: "block_1",
      actions: [
        {
          action_id: "act_login_click",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: "Click the login link in the top navigation",
          created_by: null,
          confidence_float: 1,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={onActionClick}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("1 action")).toBeDefined();
    expect(
      screen.getByText(/Click the login link in the top navigation/),
    ).toBeDefined();

    fireEvent.click(screen.getByRole("button", { name: /#1/i }));

    expect(onActionClick).toHaveBeenCalledWith({
      block,
      action: expect.objectContaining({ action_id: "act_login_click" }),
    });
  });

  it("renders loop iterations from first to last", () => {
    const iterChildA = buildBlock({
      workflow_run_block_id: "wrb_iter1_leaf",
      block_type: "http_request",
      current_index: 1,
    });
    const iterChildB = buildBlock({
      workflow_run_block_id: "wrb_iter0_leaf",
      block_type: "http_request",
      current_index: 0,
    });
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: ["alpha", "beta"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={loop}
        activeIteration={0}
        block={loop}
        subItems={[buildBlockItem(iterChildA), buildBlockItem(iterChildB)]}
        onActionClick={noop}
        onBlockItemClick={noop}
        onIterationClick={noop}
      />,
    );

    const iterations = screen.getAllByText(/iteration \d/i);
    expect(iterations.map((node) => node.textContent)).toEqual([
      "Iteration 1",
      "Iteration 2",
    ]);
    expect(screen.queryByText("No iterations")).toBeNull();
  });

  it.each([
    ["for_loop", Status.Terminated, ["alpha", "beta"], "0/2"],
    ["while_loop", Status.Completed, [], "0"],
  ] as const)(
    "labels an empty %s with status %s without a counter",
    (blockType, status, loopValues, counter) => {
      const loop = buildBlock({
        workflow_run_block_id: "wrb_empty_loop",
        block_type: blockType,
        label: "iterate_items",
        loop_values: [...loopValues],
        status,
      });

      render(
        <WorkflowRunTimelineBlockItem
          activeItem={loop}
          block={loop}
          subItems={[]}
          onActionClick={noop}
          onBlockItemClick={noop}
        />,
      );

      expect(screen.getByText("No iterations")).toBeDefined();
      expect(screen.queryByText(counter)).toBeNull();
    },
  );

  it("labels an empty loop when the run finalized with a stale running block status", () => {
    const loop = buildBlock({
      workflow_run_block_id: "wrb_stale_running_loop",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: [],
      status: Status.Running,
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={loop}
        block={loop}
        subItems={[]}
        workflowRunIsFinalized
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.getByText("No iterations")).toBeDefined();
  });

  it("does not label a running loop as empty before iterations arrive", () => {
    const loop = buildBlock({
      workflow_run_block_id: "wrb_running_loop",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: [],
      status: Status.Running,
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={loop}
        block={loop}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.queryByText("No iterations")).toBeNull();
  });

  it("expands a deep-linked loop with a selected iteration on initial mount", () => {
    // Two iteration's worth of children — both should be revealed.
    const iterChildA = buildBlock({
      workflow_run_block_id: "wrb_iter1_leaf",
      block_type: "http_request",
      current_index: 1,
    });
    const iterChildB = buildBlock({
      workflow_run_block_id: "wrb_iter0_leaf",
      block_type: "http_request",
      current_index: 0,
    });
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: ["alpha", "beta"],
    });
    render(
      <WorkflowRunTimelineBlockItem
        activeItem={loop}
        activeIteration={0}
        block={loop}
        subItems={[buildBlockItem(iterChildA), buildBlockItem(iterChildB)]}
        onActionClick={noop}
        onBlockItemClick={noop}
        onIterationClick={noop}
      />,
    );
    // Two iteration rows visible → loop expanded → R10 fix verified
    expect(screen.getAllByText(/iteration \d/i).length).toBeGreaterThanOrEqual(
      2,
    );
  });

  it("appends code line and duration to recorded action summaries in code blocks", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code",
      block_type: "code",
      label: "run_script",
      actions: [
        // Newest-first payload, matching the task-action DESC convention.
        {
          action_id: "wrb_code_action_1",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: null,
          description: "locator.click #submit",
          output: { code_line: 3, duration_ms: 1500 },
          created_by: null,
          confidence_float: null,
        },
        {
          action_id: "wrb_code_action_0",
          action_type: ActionTypes.GotoUrl,
          status: Status.Completed,
          reasoning: null,
          description: "page.goto https://example.com",
          output: { code_line: 1, duration_ms: 65000 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    // Rows read as plain language; the raw recorder trace is demoted to the row tooltip.
    const gotoRow = screen.getByText(
      /Open https:\/\/example\.com · line 1 · 1m 5s/,
    );
    const clickRow = screen.getByText(/Click · line 3 · 1\.5s/);
    expect(screen.queryByText(/locator\.click/)).toBeNull();
    expect(
      within(container)
        .getAllByRole("button")
        .some((el) => el.getAttribute("title") === "locator.click #submit"),
    ).toBe(true);
    expect(
      gotoRow.compareDocumentPosition(clickRow) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(within(container).getByText("Goto URL").className).toContain(
      "sr-only",
    );
    expect(within(container).getByText("Click").className).toContain("sr-only");
    expect(
      within(container).getByRole("button", {
        name: /Goto URL.*Open https:\/\/example\.com/,
      }),
    ).toBeDefined();
  });

  it("labels a recorded page.evaluate action as Execute JS instead of a blank badge", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_eval",
      block_type: "code",
      label: "run_script",
      actions: [
        {
          action_id: "wrb_code_eval_action_0",
          action_type: "execute_js",
          status: Status.Completed,
          reasoning: null,
          description: "page.evaluate () => document.title",
          output: { code_line: 3, duration_ms: 800 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("Execute JS")).toBeDefined();
  });

  it("humanizes an unmapped recorded action type rather than rendering a blank badge", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_unmapped",
      block_type: "code",
      label: "run_script",
      actions: [
        {
          action_id: "wrb_code_unmapped_action_0",
          action_type: "go_forward",
          status: Status.Completed,
          reasoning: null,
          description: "page.go_forward",
          output: { code_line: 2, duration_ms: 100 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("Go Forward")).toBeDefined();
  });

  it("labels the synthetic code error row as Error instead of Screenshot", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_failed",
      block_type: "code",
      label: "run_script",
      status: Status.Failed,
      actions: [
        {
          action_id: "wrb_code_failed_action_0",
          action_type: ActionTypes.NullAction,
          status: Status.Failed,
          reasoning: null,
          description: "code error at line 7",
          response: "ValueError: boom",
          output: { code_line: 7 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    const errorType = within(container).getByText("Error");
    expect(errorType.className).toContain("text-rose-700");
    expectNoPillChrome(errorType);
    expect(screen.queryByText("Screenshot")).toBeNull();
    expect(screen.getByText(/ValueError: boom · line 7/)).toBeDefined();

    const failureReason =
      "line 2: Locator.click: Timeout 3000ms exceeded." +
      "x".repeat(1100) +
      "TAIL_AFTER_CUT\nFinal URL: https://example.com/";
    const blockWithReason = buildBlock({
      workflow_run_block_id: "wrb_code_failed_reason",
      block_type: "code",
      label: "run_script",
      status: Status.Failed,
      failure_reason: failureReason,
      actions: [
        {
          action_id: "wrb_code_failed_reason_action_0",
          action_type: ActionTypes.NullAction,
          status: Status.Failed,
          reasoning: null,
          description: "code error at line 2",
          response: failureReason.slice(0, 1000),
          output: { code_line: 2 },
          created_by: null,
          confidence_float: null,
        },
        {
          action_id: "wrb_code_failed_reason_action_1",
          action_type: ActionTypes.NullAction,
          status: Status.Completed,
          reasoning: null,
          description: "recorded code step",
          output: { code_line: 1, duration_ms: 250 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    const { container: reasonContainer } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={blockWithReason}
        block={blockWithReason}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    const rowText = reasonContainer.textContent ?? "";
    expect(rowText).toContain(
      "TAIL_AFTER_CUT\nFinal URL: https://example.com/",
    );
    expect(rowText.split("line 2: Locator.click").length - 1).toBe(1);
    const errorSummary = within(reasonContainer).getByText(/TAIL_AFTER_CUT/);
    expect(errorSummary.textContent).not.toContain("· line 2");
    expect(errorSummary.className).toContain("whitespace-pre-wrap");
    expect(errorSummary.className).not.toContain("truncate");
    const stepSummary = within(reasonContainer).getByText(
      /recorded code step · line 1 · 0.3s/,
    );
    expect(stepSummary.textContent).not.toContain("TAIL_AFTER_CUT");
    expect(stepSummary.className).toContain("truncate");
  });

  it("labels non-failed synthetic code rows as steps instead of screenshots", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_synthetic",
      block_type: "code",
      label: "run_script",
      actions: [
        {
          action_id: "wrb_code_synthetic_action_0",
          action_type: ActionTypes.NullAction,
          status: Status.Completed,
          reasoning: null,
          description: "recorded code step",
          output: { code_line: 4, duration_ms: 250 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("Step")).toBeDefined();
    expect(screen.queryByText("Screenshot")).toBeNull();
    expect(screen.queryByText("Error")).toBeNull();
    expect(
      screen.getByText(/recorded code step · line 4 · 0.3s/),
    ).toBeDefined();
  });

  it("renders non-code action rows without code line metadata", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_task_null_action",
      block_type: "task_v2",
      label: "Capture page",
      actions: [
        {
          action_id: "act_screenshot",
          action_type: ActionTypes.NullAction,
          status: Status.Failed,
          reasoning: "Capture failed",
          output: { code_line: 5, duration_ms: 2000 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("Screenshot")).toBeDefined();
    expect(screen.queryByText("Error")).toBeNull();
    expect(screen.getByText(/Capture failed/)).toBeDefined();
    expect(screen.queryByText(/line 5/)).toBeNull();
  });

  it("opens no row by default, keeps a user's collapse across polls, and reveals a selection that moves inside", () => {
    const iterChild = buildBlock({
      workflow_run_block_id: "wrb_iter0_child",
      block_type: "http_request",
      current_index: 0,
      actions: [
        {
          action_id: "act_iter0",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: "Open the item",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: ["alpha"],
    });
    const subItems = [buildBlockItem(iterChild)];
    const renderLoop = (activeItem: WorkflowRunBlock) => (
      <WorkflowRunTimelineBlockItem
        activeItem={activeItem}
        block={loop}
        subItems={subItems}
        onActionClick={noop}
        onBlockItemClick={noop}
        onIterationClick={noop}
      />
    );
    const { rerender } = render(renderLoop(loop));

    expect(screen.queryAllByRole("button", { expanded: true })).toHaveLength(0);
    expect(screen.queryByText("Open the item")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    fireEvent.click(screen.getByRole("button", { name: /expand iteration/i }));
    fireEvent.click(
      screen.getByRole("button", { name: /collapse iteration/i }),
    );
    rerender(renderLoop({ ...loop }));
    expect(
      screen.getByRole("button", { name: /expand iteration/i }),
    ).toBeDefined();

    rerender(renderLoop(iterChild));
    expect(
      screen.getByRole("button", { name: /collapse iteration/i }),
    ).toBeDefined();
  });

  it("leaves an automatic selection's container closed and only highlights it", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_auto",
      block_type: "navigation",
      label: "open_site",
      actions: [
        {
          action_id: "act_auto",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: "Click the landing link",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const view = render(
      <TimelineRevealSelectionContext.Provider value={false}>
        <WorkflowRunTimelineBlockItem
          activeItem={block.actions![0]!}
          block={block}
          subItems={[]}
          onActionClick={noop}
          onBlockItemClick={noop}
        />
      </TimelineRevealSelectionContext.Provider>,
    );

    expect(screen.getByRole("button", { name: "Expand" })).toBeDefined();
    expect(screen.queryByText("Click the landing link")).toBeNull();
    expect(screen.getByRole("button", { pressed: true })).toBeDefined();
    view.unmount();

    const loop = buildBlock({
      workflow_run_block_id: "wrb_auto_loop",
      block_type: "for_loop",
      label: "iterate_items",
      loop_values: ["alpha"],
    });
    render(
      <TimelineRevealSelectionContext.Provider value={false}>
        <WorkflowRunTimelineBlockItem
          activeItem={block.actions![0]!}
          block={loop}
          subItems={[buildBlockItem({ ...block, current_index: 0 })]}
          onActionClick={noop}
          onBlockItemClick={noop}
          onIterationClick={noop}
        />
      </TimelineRevealSelectionContext.Provider>,
    );

    expect(screen.queryByText("open_site")).toBeNull();
    expect(screen.getByRole("button", { current: true })).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    expect(screen.getByRole("button", { current: true }).textContent).toContain(
      "Iteration 1",
    );
  });

  it("renders the code block step outline when the block has no recorded actions", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_outline",
      block_type: "code",
      label: "run_script",
      prompt: "Run homepage flow",
      actions: [],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "goto",
        description: "Open the homepage",
        line_start: 1,
        line_end: 1,
      },
      {
        action_type: "click",
        description: "Click the top post",
        line_start: 3,
        line_end: 5,
      },
    ];

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText(/Open the homepage/)).toBeDefined();
    expect(screen.getByText(/Click the top post/)).toBeDefined();
    expect(screen.getByText("Goto")).toBeDefined();
    const clickType = within(container).getByText("Click");
    expect(clickType.className).toContain("text-muted-foreground");
    expectNoPillChrome(clickType);
    expect(screen.getByText("L1")).toBeDefined();
    expect(screen.getByText("L3-5")).toBeDefined();
  });

  it("renders the code block label as the row name and prompt as the descriptor", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_prompt_title",
      block_type: "code",
      label: "run_script",
      prompt: "Collect invoice details",
      actions: [],
    });
    const steps: Array<CodeBlockStep> = [
      { action_type: "execute_js", description: "Run a script" },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expectRowSummary("run_script", "Collect invoice details");
    cleanup();
    const app = buildBlock({
      block_type: "integration_action",
      label: "new_folder",
      output: {
        id: "folder-1",
        web_view_link: "https://example.com/folder-1",
      },
    });
    const row = (enabled: boolean, value = app) => (
      <FeatureFlagContext.Provider value={() => enabled}>
        <WorkflowRunTimelineBlockItem
          activeItem={value}
          block={value}
          subItems={[]}
          onActionClick={noop}
          onBlockItemClick={noop}
        />
      </FeatureFlagContext.Provider>
    );
    const view = render(row(false));
    expect(screen.queryByText(/Google Drive: Create folder/)).toBeNull();
    view.rerender(row(true));
    expect(screen.getByText(/Google Drive: Create folder/)).toBeTruthy();
    expect(screen.getByText(/Folder link example.com\/folder-1/)).toBeTruthy();
    view.rerender(row(true, { ...app, status: Status.Failed }));
    expect(screen.queryByText(/Folder link/)).toBeNull();
    for (const [blockType, label, output, descriptor, result] of [
      [
        "google_sheets_read",
        "read",
        { range: "Sheet1!A1:B2" },
        "Google Sheets: Read rows",
        "Range Sheet1!A1:B2",
      ],
      [
        "google_sheets_write",
        "write",
        { rows_written: 3 },
        "Google Sheets: Write rows",
        "Rows written 3",
      ],
      [
        "file_upload",
        "upload",
        ["https://example.com/file"],
        "Google Drive: Upload files",
        "Uploaded file links 1",
      ],
      [
        "file_download",
        "download",
        { downloaded_file_urls: ["https://example.com/file"] },
        "Google Drive: Save website downloads to Drive",
        "Downloaded file links 1",
      ],
    ] as const) {
      const value = buildBlock({ block_type: blockType, label, output });
      view.rerender(row(false, value));
      expect(
        screen.queryByText((text) => text.includes(descriptor)),
      ).toBeNull();
      expect(screen.queryByText((text) => text.includes(result))).toBeNull();
      view.rerender(row(true, value));
      expect(
        screen.getByText((text) => text.includes(descriptor)),
      ).toBeTruthy();
      expect(screen.getByText((text) => text.includes(result))).toBeTruthy();
      view.rerender(row(true, { ...value, status: Status.Failed }));
      expect(screen.queryByText((text) => text.includes(result))).toBeNull();
    }
    for (const [blockType, label] of [
      ["file_upload", "s3_upload"],
      ["file_download", "s3_download"],
    ] as const) {
      view.rerender(row(true, buildBlock({ block_type: blockType, label })));
      expect(screen.queryByText(/Google Drive:/)).toBeNull();
    }
    const marker = {
      truncated: true,
      reason: "exceeded_max_run_response_value_size",
      original_count: 15,
    };
    const cappedUpload = buildBlock({
      block_type: "file_upload",
      label: "upload",
      output: ["https://example.com/file", marker],
    });
    view.rerender(row(false, cappedUpload));
    expect(screen.queryByText(/Uploaded file links 15/)).toBeNull();
    view.rerender(row(true, cappedUpload));
    expect(screen.getByText(/Uploaded file links 15/)).toBeTruthy();
    view.rerender(
      row(true, {
        ...cappedUpload,
        output: ["file", { ...marker, original_count: null }],
      }),
    );
    expect(screen.queryByText(/Uploaded file links/)).toBeNull();
    const cappedInbox = buildBlock({
      block_type: "email_inbox",
      label: "inbox_connected",
      output: { emails: [{ id: "message-1" }, marker], matched_count: 15 },
    });
    view.rerender(row(true, cappedInbox));
    expect(screen.getByText(/Emails 15/)).toBeTruthy();
    view.rerender(
      row(true, {
        ...cappedInbox,
        output: {
          emails: [{ ...marker, original_count: null }],
          matched_count: 15,
        },
      }),
    );
    expect(screen.getByText(/Matched count 15/)).toBeTruthy();
    view.rerender(
      row(true, {
        ...cappedInbox,
        output: { emails: [{ truncated: true, reason: "other" }] },
      }),
    );
    expect(screen.getByText(/Emails 1/)).toBeTruthy();
    for (const [blockType, label, descriptor] of [
      ["send_email", "gmail_native", "Gmail: Send email"],
      ["send_email", "gmail_connected", "Gmail: Send email"],
      ["email_inbox", "inbox_native", "Gmail: Read inbox"],
      ["email_inbox", "inbox_connected", "Gmail: Read inbox"],
      ["email_inbox", "outlook_connected", "Outlook: Read inbox"],
      ["email_inbox", "label", "Gmail: Label email"],
      ["email_inbox", "archive", "Gmail: Archive email"],
      ["email_inbox", "move", "Gmail: Move email"],
      ["email_inbox", "mark_read", "Gmail: Mark email read"],
    ] as const) {
      const value = buildBlock({ block_type: blockType, label });
      view.rerender(row(false, value));
      expect(
        screen.queryByText((text) => text.includes(descriptor)),
      ).toBeNull();
      view.rerender(row(true, value));
      expect(
        screen.getByText((text) => text.includes(descriptor)),
      ).toBeTruthy();
    }
    view.rerender(
      row(true, buildBlock({ block_type: "send_email", label: "smtp" })),
    );
    expect(screen.queryByText(/Gmail: Send email/)).toBeNull();
    const replay = buildBlock({
      block_type: "send_email",
      label: "gmail_connected",
      output: {
        transport: "gmail",
        outcome: "accepted",
        replayed: true,
        success: true,
        provider_message_id: "message-1",
      },
    });
    for (const enabled of [false, true]) {
      view.rerender(row(enabled, replay));
      expect(
        screen.getByText(/Gmail accepted the message \(not sent again\)/),
      ).toBeTruthy();
      expect(screen.queryByText(/Sent true|Message ID message-1/)).toBeNull();
    }
  });

  it("uses the code fallback instead of the container task URL", () => {
    const containerTaskUrl = "https://example.com/current-page";
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_step_title",
      block_type: "code",
      label: "run_script",
      task_id: "tsk_code_container",
      url: containerTaskUrl,
      prompt: null,
      actions: [],
    });
    const steps: Array<CodeBlockStep> = [
      { action_type: "execute_js", description: "Summarize the page" },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    const row = expectRowSummary("run_script", "Code block");
    expect(row.textContent).not.toContain(containerTaskUrl);
    expect(row.textContent).not.toContain("Summarize the page");
    expect(screen.getByText(/Summarize the page/)).toBeDefined();
  });

  it("prefers the code block description over its prompt in the descriptor", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_prompt_over_reasoning",
      block_type: "code",
      label: "block_1",
      prompt: "Run the homepage flow",
      description: "Planning to extract current top post details.",
      actions: [],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    const row = expectRowSummary(
      "block_1",
      "Planning to extract current top post details.",
    );
    expect(row.textContent).not.toContain("Run the homepage flow");
  });

  it("falls back to Code when a code block has no label", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_bare",
      block_type: "code",
      label: null,
      prompt: null,
      description: null,
      actions: [],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expectRowSummary("Code", "Code block");
  });

  it("selects the block when a code step row is clicked", () => {
    const onBlockItemClick = vi.fn();
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_outline_click",
      block_type: "code",
      label: "run_script",
      prompt: "Run homepage flow",
      actions: [],
    });
    const steps: Array<CodeBlockStep> = [
      { action_type: "goto", description: "Open the homepage", line_start: 1 },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={onBlockItemClick}
      />,
    );
    expandAllRows();

    fireEvent.click(screen.getByText(/Open the homepage/));
    expect(onBlockItemClick).toHaveBeenCalledWith(block);
  });

  it("marks definition steps after the failure line as 'didn't run' in a failed code block", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_partial_fail",
      block_type: "code",
      label: "run_script",
      prompt: "Run the saved script",
      status: Status.Failed,
      actions: [
        // DESC payload: the synthetic error row is newest.
        {
          action_id: "wrb_code_err",
          action_type: ActionTypes.NullAction,
          status: Status.Failed,
          reasoning: null,
          description: "code error at line 3",
          response: "ValueError: boom",
          output: { code_line: 3 },
          created_by: null,
          confidence_float: null,
        },
        {
          action_id: "wrb_code_goto",
          action_type: ActionTypes.GotoUrl,
          status: Status.Completed,
          reasoning: null,
          description: "page.goto https://example.com",
          output: { code_line: 1, duration_ms: 500 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "goto_url",
        description: "Open the homepage",
        line_start: 1,
      },
      { action_type: "click", description: "Submit the form", line_start: 3 },
      { action_type: "extract", description: "Read the result", line_start: 5 },
      {
        action_type: "execute_js",
        description: "Summarize the page",
        line_start: 7,
        line_end: 8,
      },
    ];

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    // Only the steps strictly after the failure line (3) are "didn't run".
    const didntRun = screen.getAllByText(/didn't run/i);
    expect(didntRun.length).toBe(2);
    expect(screen.getByText(/Read the result/)).toBeDefined();
    expect(screen.getByText(/Summarize the page/)).toBeDefined();
    const skippedType = within(container).getByText("Extract Data");
    expect(skippedType.className).toContain("text-muted-foreground");
    expectNoPillChrome(skippedType);
    // The executed goto step (line 1) reads its plain-English step copy in its
    // fired action row, not as a didn't-run row.
    expect(screen.getByText(/Open the homepage · line 1/)).toBeDefined();
    // The step at the failure line (3) executed no fired action and is not after
    // the failure, so it surfaces nowhere.
    expect(screen.queryByText(/Submit the form/)).toBeNull();
    // Neutral muted tone — never the rose error tone.
    expect(didntRun[0]!.className).toMatch(/text-muted-foreground/);
    expect(didntRun[0]!.className).not.toMatch(/rose/);
  });

  it("renders no 'didn't run' rows when the code block fails at or after its last step", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_fail_last",
      block_type: "code",
      label: "run_script",
      status: Status.Failed,
      actions: [
        {
          action_id: "wrb_code_err_last",
          action_type: ActionTypes.NullAction,
          status: Status.Failed,
          reasoning: null,
          description: "code error at line 9",
          response: "Boom",
          output: { code_line: 9 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      { action_type: "goto", description: "Open the homepage", line_start: 1 },
      { action_type: "click", description: "Submit the form", line_start: 3 },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.queryByText(/didn't run/i)).toBeNull();
  });

  it("skips definition steps without a line position when marking 'didn't run'", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_null_line",
      block_type: "code",
      label: "run_script",
      prompt: "Run the saved script",
      status: Status.Failed,
      actions: [
        {
          action_id: "wrb_code_err_null",
          action_type: ActionTypes.NullAction,
          status: Status.Failed,
          reasoning: null,
          description: "code error at line 2",
          response: "Boom",
          output: { code_line: 2 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "extract",
        description: "Has a line position",
        line_start: 5,
      },
      { action_type: "execute_js", description: "No line position" },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getAllByText(/didn't run/i).length).toBe(1);
    expect(screen.getByText(/Has a line position/)).toBeDefined();
    expect(screen.queryByText(/No line position/)).toBeNull();
  });

  it("does not mark steps as 'didn't run' for a successful code block", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_success",
      block_type: "code",
      label: "run_script",
      status: Status.Completed,
      actions: [
        {
          action_id: "wrb_code_ok",
          action_type: ActionTypes.GotoUrl,
          status: Status.Completed,
          reasoning: null,
          description: "page.goto https://example.com",
          output: { code_line: 1, duration_ms: 500 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      { action_type: "extract", description: "A later step", line_start: 5 },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.queryByText(/didn't run/i)).toBeNull();
  });

  it("does not infer skipped steps when a failed code block has no synthetic error row", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_failed_without_error_row",
      block_type: "code",
      label: "run_script",
      prompt: "Run cached code",
      status: Status.Failed,
      actions: [
        {
          action_id: "wrb_code_goto_only",
          action_type: ActionTypes.GotoUrl,
          status: Status.Completed,
          reasoning: null,
          description: "page.goto https://example.com",
          output: { code_line: 1, duration_ms: 500 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      { action_type: "goto", description: "Open the homepage", line_start: 1 },
      { action_type: "extract", description: "Read the result", line_start: 5 },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );

    expect(screen.queryByText(/didn't run/i)).toBeNull();
    expect(screen.queryByText(/Read the result/)).toBeNull();
  });

  it("prefers recorded actions over the step outline for code blocks", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_actions_win",
      block_type: "code",
      label: "run_script",
      prompt: "Run cached code",
      actions: [
        {
          action_id: "wrb_code_action_0",
          action_type: ActionTypes.GotoUrl,
          status: Status.Completed,
          reasoning: null,
          description: "page.goto https://example.com",
          output: { code_line: 1, duration_ms: 500 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "goto",
        description: "Outline step that should be hidden",
      },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(
      screen.getByText(/Open https:\/\/example\.com · line 1/),
    ).toBeDefined();
    expect(screen.queryByText("Outline step that should be hidden")).toBeNull();
  });

  it("leads a fired code action row with the matched definition step's plain English", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_plain_english",
      block_type: "code",
      label: "run_script",
      prompt: "Run cached code",
      actions: [
        {
          action_id: "wrb_code_extract",
          action_type: ActionTypes.extract,
          status: Status.Completed,
          reasoning: null,
          description: "page.extract",
          output: { code_line: 12, duration_ms: 500 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "extract",
        description: "Extract the product details",
        line_start: 12,
        line_end: 12,
      },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    // The same plain-English copy as the editor, not the raw page.extract call.
    expect(
      screen.getByText(/Extract the product details · line 12/),
    ).toBeDefined();
    expect(screen.queryByText(/page\.extract/)).toBeNull();
    // The readable action type stays as plain text.
    expect(screen.getByText("Extract Data")).toBeDefined();
  });

  it("matches a fired code action to a multi-line step by range containment", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_range",
      block_type: "code",
      label: "run_script",
      prompt: "Run cached code",
      actions: [
        {
          action_id: "wrb_code_range_action",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: null,
          description: "page.click",
          output: { code_line: 4, duration_ms: 200 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "click",
        description: "Submit the application",
        line_start: 3,
        line_end: 6,
      },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText(/Submit the application · line 4/)).toBeDefined();
  });

  it("falls back to the readable action type when no definition step matches a fired code action", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_code_no_match",
      block_type: "code",
      label: "run_script",
      prompt: "Run cached code",
      actions: [
        {
          action_id: "wrb_code_no_match_action",
          action_type: ActionTypes.extract,
          status: Status.Completed,
          reasoning: null,
          description: null,
          output: { code_line: 99 },
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });
    const steps: Array<CodeBlockStep> = [
      {
        action_type: "extract",
        description: "A step on another line",
        line_start: 1,
      },
    ];

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={block}
        block={block}
        subItems={[]}
        codeStepsByLabel={new Map([["run_script", steps]])}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    // No matching step and no reasoning — the readable action type carries the row.
    expect(screen.getByText("Extract Data")).toBeDefined();
    expect(screen.queryByText(/A step on another line/)).toBeNull();
  });

  it("renders markdown in an action's reasoning instead of its source syntax", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_markdown_reasoning",
      block_type: "task",
      label: "extract_invoices",
      actions: [
        {
          action_id: "act_markdown",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: "**Navigating account details** then reading the table",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    const { container } = render(
      <WorkflowRunTimelineBlockItem
        activeItem={null}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("Navigating account details").tagName).toBe(
      "STRONG",
    );
    expect(container.textContent).not.toContain("**");
  });

  it("renders a typed value verbatim, since only the model's prose is markdown", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_literal_value",
      block_type: "login",
      label: "login",
      actions: [
        {
          action_id: "act_typed",
          action_type: ActionTypes.InputText,
          status: Status.Completed,
          reasoning: null,
          text: "a*b*c_d_e",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={null}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText(/a\*b\*c_d_e/)).toBeDefined();
  });

  it("falls back to the action's intention when it carries no other prose", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_intention",
      block_type: "task",
      label: "answer",
      actions: [
        {
          action_id: "act_intention",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: null,
          text: null,
          response: null,
          intention: "Answer **which** plan is active",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={null}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText("which").tagName).toBe("STRONG");
    expect(screen.getByText(/plan is active/)).toBeDefined();
  });

  // Task V3 persists its own navigations as goto_url rows whose url never reaches the client: the
  // intention says where it meant to go and only the response says the page was a dead end.
  it("shows a recorded outcome alongside the intention it followed", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_dead_end",
      block_type: "task",
      label: "contact",
      actions: [
        {
          action_id: "act_dead_end",
          action_type: ActionTypes.GotoUrl,
          status: Status.Failed,
          reasoning: null,
          text: null,
          intention: "Tried to navigate to https://example.com/contact-us/",
          response: "https://example.com/contact-us/ (HTTP 404, dead end)",
          description: "task_v3 goto https://example.com/contact-us/",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={null}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    expect(screen.getByText(/Tried to navigate to/)).toBeDefined();
    expect(screen.getByText(/HTTP 404, dead end/)).toBeDefined();
  });

  // A Task V3 turn that emits only tool calls persists every action of that round with no prose at
  // all, which used to leave the row as a bare icon and index.
  it("falls back to a visible action type when an action carries no prose", () => {
    const block = buildBlock({
      workflow_run_block_id: "wrb_no_prose",
      block_type: "login",
      label: "login",
      actions: [
        {
          action_id: "act_no_prose",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          reasoning: null,
          text: null,
          response: null,
          intention: null,
          description: "task_v3 click #sign-in",
          created_by: null,
          confidence_float: null,
        },
      ] as unknown as WorkflowRunBlock["actions"],
    });

    render(
      <WorkflowRunTimelineBlockItem
        activeItem={null}
        block={block}
        subItems={[]}
        onActionClick={noop}
        onBlockItemClick={noop}
      />,
    );
    expandAllRows();

    const summary = screen.getByText("Click", {
      selector: "[aria-hidden='true']",
    });
    expect(summary.className).not.toContain("sr-only");
    expect(
      screen.getByRole("button", { name: /Click/ }).getAttribute("title"),
    ).toBe("click #sign-in");
  });

  describe("agent step with a tool call trail", () => {
    const agentStep = buildBlock({
      workflow_run_block_id: "wrb_agent",
      block_type: "agent_step",
      label: "agent",
      actions: [
        {
          action_id: "act_stray",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          text: "Click before any call",
          created_at: "2026-01-01T00:00:00.500000",
        },
        {
          action_id: "act_click",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          text: "Click the go button",
          created_at: "2026-01-01T00:00:01.500000",
        },
        {
          action_id: "act_edge",
          action_type: ActionTypes.Click,
          status: Status.Completed,
          text: "Click on the shared edge",
          created_at: "2026-01-01T00:00:02",
        },
      ] as unknown as WorkflowRunBlock["actions"],
      tool_calls: [
        {
          index: 1,
          tool: "page_goto",
          status: Status.Completed,
          started_at: "2026-01-01T00:00:01+00:00",
          finished_at: "2026-01-01T00:00:02+00:00",
          arguments: '{"url": "https://example.com/"}',
        },
        {
          index: 2,
          tool: "page_fill",
          status: Status.Completed,
          started_at: "2026-01-01T00:00:02+00:00",
          finished_at: "2026-01-01T00:00:02.900000+00:00",
          arguments: '{"text": "hello"}',
        },
        {
          index: 3,
          tool: "browser_task",
          block_type: "task",
          label: "agent_task_3",
          status: Status.Completed,
          started_at: "2026-01-01T00:00:03+00:00",
          finished_at: "2026-01-01T00:00:03.500000+00:00",
          arguments: '{"url": "https://example.org/"}',
        },
        {
          index: 4,
          tool: "finish",
          status: Status.Completed,
          started_at: "2026-01-01T00:00:04+00:00",
          finished_at: "2026-01-01T00:00:05+00:00",
          arguments: "{}",
        },
      ],
    });
    const taskChild = buildBlockItem(
      buildBlock({
        workflow_run_block_id: "wrb_task",
        parent_workflow_run_block_id: "wrb_agent",
        block_type: "task",
        label: "agent_task_3",
        actions: [
          {
            action_id: "act_task",
            action_type: ActionTypes.Click,
            status: Status.Completed,
            text: "Click inside the browser task",
            created_at: "2026-01-01T00:00:03.200000",
          },
        ] as unknown as WorkflowRunBlock["actions"],
      }),
    );

    function renderStep(
      runId: string,
      activeItem: ActionsApiResponse | null = null,
    ) {
      render(
        <MemoryRouter initialEntries={[`/?wr=${runId}`]}>
          <WorkflowRunTimelineBlockItem
            activeItem={activeItem}
            block={agentStep}
            subItems={[taskChild]}
            onActionClick={noop}
            onBlockItemClick={noop}
          />
        </MemoryRouter>,
      );
    }

    const following = (a: Node, b: Node) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

    it("lists each page action once, under the call that made it, with only the calls numbered", () => {
      renderStep("wr_1");
      expandAllRows();
      const row = (text: string) => {
        expect(screen.getAllByText(text)).toHaveLength(1);
        return screen.getByText(text);
      };

      expect(following(row("Go to URL"), row("Click the go button"))).toBe(
        true,
      );
      expect(following(row("Click the go button"), row("Input Text"))).toBe(
        true,
      );
      expect(
        following(row("Input Text"), row("Click on the shared edge")),
      ).toBe(true);
      expect(
        following(row("Click on the shared edge"), row("Browser Task")),
      ).toBe(true);
      expect(
        following(row("Browser Task"), row("Click inside the browser task")),
      ).toBe(true);
      expect(
        following(row("Click inside the browser task"), row("Finish")),
      ).toBe(true);
      expect(following(row("Finish"), row("Click before any call"))).toBe(true);
      expect(
        screen.getAllByText(/^#\d+$/).map((index) => index.textContent),
      ).toEqual(["#1", "#2", "#3", "#4"]);
    });

    it("marks the selected call, and drops a selection made on another run", () => {
      useRunViewStore.getState().pinFrame("wrb_agent", null, {
        runId: "wr_0",
        workflowRunBlockId: "wrb_agent",
        index: 2,
      });
      renderStep("wr_1");
      const callButton = (title: string) =>
        screen.getByText(title).closest("button");

      expect(callButton("Input Text")?.getAttribute("aria-pressed")).toBe(
        "false",
      );

      fireEvent.click(screen.getByText("Go to URL"));

      expect(callButton("Go to URL")?.getAttribute("aria-pressed")).toBe(
        "true",
      );
      expect(callButton("Finish")?.getAttribute("aria-pressed")).toBe("false");

      act(() => useRunViewStore.getState().jumpToLive());

      expect(callButton("Go to URL")?.getAttribute("aria-pressed")).toBe(
        "false",
      );
      expect(useRunViewStore.getState().selectedAgentStepCall).toBeNull();
    });

    it("selects a block call from its row, titled and numbered as on the canvas", () => {
      renderStep("wr_1");
      expandAllRows();

      fireEvent.click(screen.getByText("Browser Task"));

      expect(useRunViewStore.getState().selectedAgentStepCall).toEqual({
        runId: "wr_1",
        workflowRunBlockId: "wrb_agent",
        index: 3,
      });
      expect(useRunViewStore.getState().pinnedFrameId).toBe("wrb_task");
      expect(
        screen.getByText("Browser Task").closest("button")?.textContent,
      ).toContain("#3");
    });

    it("highlights only the selected call, not the action it pinned", () => {
      const pinned = agentStep.actions?.find(
        (action) => action.action_id === "act_click",
      );
      useRunViewStore.getState().pinFrame("act_click", null, {
        runId: "wr_1",
        workflowRunBlockId: "wrb_agent",
        index: 1,
      });
      renderStep("wr_1", pinned ?? null);

      expect(
        screen
          .getByText("Go to URL")
          .closest("button")
          ?.getAttribute("aria-pressed"),
      ).toBe("true");
      expect(
        screen
          .getByText("Click the go button")
          .closest("button")
          ?.getAttribute("aria-pressed"),
      ).toBe("false");
    });
  });
});
