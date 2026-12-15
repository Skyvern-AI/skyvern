// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import { ActionTypes, Status, type ActionsApiResponse } from "@/api/types";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type { WorkflowParameter } from "../../types/workflowTypes";
import { RunBlockCard } from "./RunBlockCard";
import { getDiagnosticsPath } from "./blockDiagnosticsPath";

afterEach(cleanup);

function buildBlock(
  overrides: Partial<WorkflowRunBlock> = {},
): WorkflowRunBlock {
  return {
    workflow_run_block_id: "wrb_1",
    workflow_run_id: "wr_1",
    parent_workflow_run_block_id: null,
    block_type: "navigation",
    label: "open_site",
    description: "Open the portal and sign in.",
    title: null,
    status: Status.Completed,
    failure_reason: null,
    output: { extracted_information: { total: 12 } },
    continue_on_failure: false,
    task_id: "tsk_1",
    url: null,
    navigation_goal: "Sign in",
    navigation_payload: null,
    data_extraction_goal: null,
    data_schema: null,
    terminate_criterion: null,
    complete_criterion: null,
    include_action_history_in_verification: null,
    engine: null,
    actions: null,
    created_at: "2026-01-01T00:00:00Z",
    modified_at: "2026-01-01T00:00:10Z",
    duration: 10,
    loop_values: null,
    current_value: null,
    current_index: null,
    ...overrides,
  };
}

function buildAction(
  overrides: Partial<ActionsApiResponse> = {},
): ActionsApiResponse {
  return {
    action_id: "act_1",
    action_type: ActionTypes.Click,
    status: Status.Completed,
    task_id: "tsk_1",
    step_id: "stp_1",
    step_order: 0,
    action_order: 0,
    confidence_float: null,
    description: null,
    reasoning: null,
    intention: null,
    response: null,
    created_by: null,
    text: null,
    ...overrides,
  };
}

function timelineFor(block: WorkflowRunBlock): Array<WorkflowRunTimelineItem> {
  return [
    {
      type: "block",
      block,
      thought: null,
      children: [],
      created_at: block.created_at,
      modified_at: block.modified_at,
    },
  ];
}

function renderCard(
  props: Partial<React.ComponentProps<typeof RunBlockCard>> & {
    block?: WorkflowRunBlock;
  } = {},
) {
  const block = props.block ?? buildBlock();
  return render(
    <MemoryRouter>
      <RunBlockCard
        activeItem={props.activeItem === undefined ? block : props.activeItem}
        timeline={props.timeline ?? timelineFor(block)}
        runFinalized
        runParameters={props.runParameters}
      />
    </MemoryRouter>,
  );
}

describe("RunBlockCard", () => {
  it("shows the block name and type with Summary and Prompt collapsed", () => {
    renderCard();
    expect(screen.getByText("open_site")).toBeTruthy();
    expect(screen.getByText("Browser Task")).toBeTruthy();
    expect(
      screen
        .getByRole("button", { name: "Summary" })
        .getAttribute("aria-pressed"),
    ).toBe("false");
    expect(screen.getByRole("button", { name: "Prompt" })).toBeTruthy();
    expect(screen.queryByText("Open the portal and sign in.")).toBeNull();
    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.queryByText("wrb_1")).toBeNull();
    expect(screen.queryByText(/extracted/i)).toBeNull();
    expect(screen.queryByText("Sign in")).toBeNull();
  });

  it("links Diagnostics as an icon-only control opening a new tab", () => {
    renderCard();
    const link = screen.getByRole("link", { name: "Diagnostics" });
    expect(link.getAttribute("href")).toBe("/tasks/tsk_1/diagnostics");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.textContent).toBe("");
  });

  it("links an agent-trigger block to its child run, and nothing without a task", () => {
    renderCard({ block: buildBlock({ task_id: null }) });
    expect(screen.queryByRole("link")).toBeNull();
    cleanup();
    renderCard({
      block: buildBlock({
        block_type: "workflow_trigger",
        task_id: null,
        failure_reason: "Child run failed.",
        output: {
          workflow_run_id: "wr_child",
          status: "failed",
          outputs: { total: 12 },
        },
      }),
    });
    const link = screen.getByRole("link", { name: "Triggered run" });
    expect(link.getAttribute("href")).toBe("/runs/wr_child");
    expect(link.textContent).toBe("");
    expect(screen.queryByRole("link", { name: "Diagnostics" })).toBeNull();
    expect(screen.queryByText(/failed/i)).toBeNull();
    expect(screen.queryByText(/total/)).toBeNull();
  });

  it("resolves a selected action to its block and deep-links its step", () => {
    const action = buildAction();
    const block = buildBlock({ actions: [action] });
    renderCard({ block, activeItem: action });
    expect(screen.getByText("open_site")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Diagnostics" }).getAttribute("href"),
    ).toBe("/tasks/tsk_1/diagnostics?step_id=stp_1&step=0");
  });

  it("renders nothing when no block is selected", () => {
    const { container } = renderCard({ activeItem: "stream" });
    expect(container.textContent).toBe("");
    cleanup();
    const { container: empty } = renderCard({ activeItem: null });
    expect(empty.textContent).toBe("");
  });

  it("falls back to the block type as the title for an unlabeled block", () => {
    renderCard({ block: buildBlock({ label: null }) });
    expect(screen.getAllByText("Browser Task")).toHaveLength(1);
  });

  it("opens Prompt on a URL-only block and never shows a secret input", () => {
    renderCard({
      block: buildBlock({
        navigation_goal: null,
        url: "https://example.com/?key={{ api_key+1 }}",
      }),
      runParameters: [
        ["api_key", "s3cret", { sensitivity: "secret" } as WorkflowParameter],
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: "Prompt" }));
    const pill = screen.getByText("api_key+1");
    fireEvent.focus(pill.parentElement!);
    expect(screen.getAllByText("Run input api_key").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Hidden").length).toBeGreaterThan(0);
    expect(screen.queryByText(/s3cret/)).toBeNull();
  });
});

describe("getDiagnosticsPath", () => {
  it("counts a retried step so the index points at the retry", () => {
    const first = buildAction({ action_id: "a1", step_id: "s1" });
    const retry = buildAction({ action_id: "a2", step_id: "s2" });
    const block = buildBlock({ actions: [first, retry] });
    expect(getDiagnosticsPath("tsk_1", block, retry)).toBe(
      "/tasks/tsk_1/diagnostics?step_id=s2&step=1",
    );
  });
});
