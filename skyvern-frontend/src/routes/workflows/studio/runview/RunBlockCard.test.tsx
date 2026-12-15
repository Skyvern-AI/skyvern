// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import { ActionTypes, Status, type ActionsApiResponse } from "@/api/types";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import type {
  WorkflowBlock,
  WorkflowParameter,
} from "../../types/workflowTypes";
import { RunBlockCard } from "./RunBlockCard";
import { maskAddress } from "./blockCardPrompt";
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
        definitionBlocks={props.definitionBlocks}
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

  it("opens Prompt on a URL-only block and never shows a secret input, request header, literal query or fragment value", () => {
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
    cleanup();
    renderCard({
      block: buildBlock({ block_type: "http_request", label: "call_api" }),
      definitionBlocks: [
        {
          block_type: "http_request",
          label: "call_api",
          method: "post",
          url: " https://user:pw@example.com/api/AbCdEf1234567890XyZqRs;sid=Zz9?token=abc&flag",
          description: "Calls the vendor API.",
          headers: {
            Authorization: "Bearer header-token",
            "Content-Type": "application/json",
          },
          body: { vendor: "Acme Supply" },
        } as unknown as WorkflowBlock,
      ],
    });
    expect(screen.queryByRole("button", { name: "Prompt" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.getByText("POST")).toBeTruthy();
    expect(
      screen.getByText(
        "https://••••@example.com/api/••••;sid=••••?token=••••&••••",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/Calls the vendor API/)).toBeNull();
    expect(document.body.textContent).toContain("Authorization: ••••");
    expect(document.body.textContent).toContain(
      "Content-Type: application/json",
    );
    fireEvent.click(screen.getByRole("button", { name: "Body" }));
    expect(screen.getByRole("group", { name: "JSON actions" })).toBeTruthy();
    expect(document.body.textContent).toContain('"vendor": "Acme Supply"');
    expect(document.body.textContent).not.toMatch(
      /header-token|Bearer|abc|flag|pw@|AbCdEf1234567890XyZqRs|Zz9/,
    );
    expect(
      maskAddress(
        "{{ base }}/v1/orders?token=t0k&id={{ order_id }}&q=a{{ x }}#top",
      ),
    ).toBe(
      "{{ base }}/v1/orders?token=••••&id={{ order_id }}&q=••••{{ x }}#••••",
    );
    expect(
      maskAddress("https://api.example.com/cb#access_token=s1&state={{ s }}"),
    ).toBe("https://api.example.com/cb#access_token=••••&state={{ s }}");
    expect(maskAddress("https://api.example.com/x?s2")).toBe(
      "https://api.example.com/x?••••",
    );
    expect(
      maskAddress(
        "https://example.com/f/550e8400-e29b-41d4-a716-446655440000/my-long-article-slug-2024/{{ id }}",
        { pathTokens: true },
      ),
    ).toBe(
      "https://example.com/f/550e8400-e29b-41d4-a716-446655440000/my-long-article-slug-2024/{{ id }}",
    );
    for (const token of [
      "0123456789abcdef0123456789abcdef",
      "key_abcdefghijklmnop1234",
      "ABCDEF0123456789ABCDEF0123",
      "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0.c2ln",
    ]) {
      expect(
        maskAddress(`https://example.com/hooks/${token}/send`, {
          pathTokens: true,
        }),
      ).toBe("https://example.com/hooks/••••/send");
    }
    for (const userinfo of [
      " https://admin:pw@example.com/x ",
      "{{ scheme }}://admin:pw@example.com/x",
      "//admin:pw@example.com/x",
      "admin:pw@example.com:22/x",
    ]) {
      expect(maskAddress(userinfo)).not.toMatch(/admin|pw/);
    }
    expect(maskAddress("https://example.com/users/@me")).toBe(
      "https://example.com/users/@me",
    );
    expect(maskAddress("https://example.com/x?email=a@b.example")).toBe(
      "https://example.com/x?email=••••",
    );
    expect(
      maskAddress(
        "https://example.com/x?key={{ 'lit_abc123' }}&t={{ t | default(\"abc\") }}",
      ),
    ).toBe("https://example.com/x?key=••••&t=••••");
    cleanup();
    renderCard({
      block: buildBlock({ block_type: "print_page", label: "save_page" }),
      definitionBlocks: [
        {
          block_type: "print_page",
          label: "save_page",
          capture_format: "png",
          format: "A4",
          landscape: true,
        } as unknown as WorkflowBlock,
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.getByText("Save page as PNG")).toBeTruthy();
    cleanup();
    renderCard({
      block: buildBlock({ block_type: "send_email", label: "notify" }),
      definitionBlocks: [
        {
          block_type: "send_email",
          label: "notify",
          recipients: ["ap@example.com", "{{ approver }}"],
          cc: ["ops@example.com"],
          bcc: ["audit@example.com", "legal@example.com"],
          subject: "Ready",
          body: "Done",
        } as unknown as WorkflowBlock,
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: "Prompt" }));
    expect(screen.getByText(/^ap@example\.com,/)).toBeTruthy();
    expect(screen.getByText("approver")).toBeTruthy();
    expect(screen.getByText("1 address · Bcc 2 addresses")).toBeTruthy();
    expect(screen.queryByText("Bcc")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    expect(screen.getByText("ops@example.com")).toBeTruthy();
    expect(screen.getByText("Bcc")).toBeTruthy();
    expect(
      screen.getByText("audit@example.com, legal@example.com"),
    ).toBeTruthy();
    expect(screen.queryByText(/recipient/)).toBeNull();
    cleanup();
    renderCard({
      block: buildBlock({ block_type: "file_upload", label: "archive" }),
      definitionBlocks: [
        {
          block_type: "file_upload",
          label: "archive",
          storage_type: "s3",
          s3_bucket: "reports",
          path: "daily",
          prompt: null,
        } as unknown as WorkflowBlock,
      ],
    });
    expect(screen.queryByRole("button", { name: "Prompt" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.getByText("Upload to S3 · reports/daily")).toBeTruthy();
    cleanup();
    renderCard({
      block: buildBlock({ block_type: "wait", label: "pause" }),
      definitionBlocks: [
        {
          block_type: "wait",
          label: "pause",
          description: "Waits for the export.",
        } as unknown as WorkflowBlock,
      ],
    });
    expect(screen.queryByRole("button", { name: "Settings" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Prompt" }));
    expect(screen.getByText("Waits for the export.")).toBeTruthy();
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
