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
  Parameter,
  WorkflowBlock,
  WorkflowParameter,
} from "../../types/workflowTypes";
import { RunBlockCard } from "./RunBlockCard";
import { maskAddress } from "./blockCardPrompt";
import {
  resolvePillTarget,
  resolveVariableRunValue,
  RunValueSourcesContext,
  type RunValueScope,
} from "./variableRunValue";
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
  it("shows the block name and type with Summary open and Prompt collapsed", () => {
    const { rerender } = renderCard();
    expect(screen.getByText("open_site")).toBeTruthy();
    expect(screen.getByText("Browser Task")).toBeTruthy();
    const pressed = (name: string) =>
      screen.getByRole("button", { name }).getAttribute("aria-pressed");
    expect(pressed("Summary")).toBe("true");
    expect(pressed("Prompt")).toBe("false");
    expect(screen.getByText("Open the portal and sign in.")).toBeTruthy();
    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.queryByText("wrb_1")).toBeNull();
    expect(screen.queryByText(/extracted/i)).toBeNull();
    expect(screen.queryByText("Sign in")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Summary" }));
    expect(pressed("Summary")).toBe("false");
    expect(screen.queryByText("Open the portal and sign in.")).toBeNull();
    const show = (block: WorkflowRunBlock) =>
      rerender(
        <MemoryRouter>
          <RunBlockCard
            activeItem={block}
            timeline={timelineFor(block)}
            runFinalized
          />
        </MemoryRouter>,
      );
    show(buildBlock({ status: Status.Running }));
    expect(pressed("Summary")).toBe("false");
    show(
      buildBlock({
        workflow_run_block_id: "wrb_2",
        label: "verify_field_required",
        description: "Confirms the field is saved as Required.",
      }),
    );
    expect(pressed("Summary")).toBe("true");
    expect(
      screen.getByText("Confirms the field is saved as Required."),
    ).toBeTruthy();
    show(
      buildBlock({
        workflow_run_block_id: "wrb_3",
        label: "search_records",
        description: null,
        output: { limit_reached: { name: "max_seconds", value: 1800 } },
      }),
    );
    expect(screen.queryByRole("button", { name: "Summary" })).toBeNull();
    expect(pressed("Prompt")).toBe("false");
    expect(screen.queryByText("Sign in")).toBeNull();
    const warning = "Hit the 30-minute limit. The result may be incomplete.";
    expect(screen.getByText(warning)).toBeTruthy();
    // Opening and closing Prompt before the summary arrives does not close it.
    fireEvent.click(screen.getByRole("button", { name: "Prompt" }));
    fireEvent.click(screen.getByRole("button", { name: "Prompt" }));
    show(
      buildBlock({
        workflow_run_block_id: "wrb_3",
        label: "search_records",
        description: "Finds the record by its ID.",
      }),
    );
    expect(pressed("Summary")).toBe("true");
    expect(screen.queryByText(warning)).toBeNull();

    // The pane unmounts the card while it shows Inputs or Outputs; a Summary
    // the user closed stays closed when the card comes back on that block.
    const block = buildBlock({
      workflow_run_block_id: "wrb_2",
      description: "Confirms the field is saved as Required.",
    });
    const remount = (key: string, closedOn: string) =>
      rerender(
        <MemoryRouter>
          <RunBlockCard
            key={key}
            activeItem={block}
            timeline={timelineFor(block)}
            runFinalized
            closedBlockId={closedOn}
          />
        </MemoryRouter>,
      );
    remount("back", "wrb_2");
    expect(pressed("Summary")).toBe("false");
    remount("other", "wrb_1");
    expect(pressed("Summary")).toBe("true");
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
    const input = (
      key: string,
      value: unknown,
      parameter: Partial<WorkflowParameter> | null = {},
    ): [string, unknown, WorkflowParameter?] => [
      key,
      value,
      parameter === null
        ? undefined
        : ({
            key,
            parameter_type: "workflow",
            workflow_parameter_type: "string",
            ...parameter,
          } as WorkflowParameter),
    ];
    const loop = buildBlock({
      workflow_run_block_id: "wrb_loop",
      block_type: "for_loop",
      label: "each_invoice",
      output: null,
      loop_values: [{ id: "inv-1" }, { id: "inv-2" }],
    });
    const earlier = buildBlock({
      workflow_run_block_id: "wrb_extract",
      label: "extract_invoice",
      created_at: "2026-01-01T00:00:01Z",
      output: {
        extracted_information: { total: 12 },
        token: "*****",
        session: "placeholder_ab12_token",
        child: "[redacted]",
        note: "approved by key-1234-abcd",
        downloaded_files: [
          {
            url: "https://files.example.com/a/invoice.pdf?X-Amz-Signature=sig",
            filename: null,
          },
        ],
        page: { _truncated: true },
      },
      parent_workflow_run_block_id: "wrb_loop",
      current_index: 1,
    });
    const selected = buildBlock({
      workflow_run_block_id: "wrb_fill",
      label: "fill_form",
      created_at: "2026-01-01T00:00:02Z",
      parent_workflow_run_block_id: "wrb_loop",
      current_index: 1,
      current_value: "{'id': 'inv-2'}",
    });
    const wrapped = (label: string, value: string) =>
      timelineFor(
        buildBlock({
          workflow_run_block_id: `wrb_${label}`,
          block_type: "text_prompt",
          label,
          output: { value },
        }),
      );
    const scope: RunValueScope = {
      workflowRunId: "wr_1",
      workflowId: "w_1",
      workflowPermanentId: "wpid_1",
      workflowTitle: "Invoice sync",
      browserSessionId: null,
      definitionParameters: (
        [
          ["credential", { credential_id: "login" }],
          [
            "bitwarden_login_credential",
            { bitwarden_item_id: "00000000-0000-0000-0000-000000000001" },
          ],
          ["bitwarden_sensitive_information", {}],
          ["bitwarden_credit_card_data", { bitwarden_item_id: "{{ card }}" }],
          ["onepassword", { item_id: "op_item_000000000000000001" }],
          ["azure_vault_credential", {}],
          ["aws_secret", {}],
          ["azure_secret", {}],
          ["context", {}],
          [
            "credential",
            {
              key: "p_pool",
              credential_id: "cred_000000000000000002",
              credential_ids: [
                "cred_000000000000000002",
                "cred_000000000000000003",
              ],
            },
          ],
          [
            "credential",
            {
              key: "p_blanked",
              credential_id: "",
              fallback_credential_ids: ["cred_000000000000000004"],
            },
          ],
          [
            "credential",
            {
              key: "p_fallback",
              credential_id: "login",
              fallback_credential_ids: [
                "cred_000000000000000004",
                "cred_000000000000000001",
              ],
            },
          ],
        ] as const
      ).map(
        ([type, fields]) =>
          ({ key: `p_${type}`, parameter_type: type, ...fields }) as Parameter,
      ),
      definitionBlocks: [
        { block_type: "navigation", label: "not_yet" } as WorkflowBlock,
      ],
      timeline: [
        {
          ...timelineFor(loop)[0]!,
          children: [...timelineFor(earlier), ...timelineFor(selected)],
        },
        ...wrapped("get_status", "approved"),
        ...wrapped("get_hold_reason", "missing receipt"),
        ...wrapped("get_code", "key-1234-abcd"),
      ],
      runOutputs: {
        get_status_output: "approved",
        get_hold_reason_output: { value: "missing receipt" },
        get_code_output: "key-1234-abcd",
      },
      inputs: [
        input("vendor", "Acme Supply"),
        input(
          "config",
          { region: { code: "us-east" } },
          {
            workflow_parameter_type: "json",
          },
        ),
        input("api_key", "[REDACTED_SECRET]", { sensitivity: "secret" }),
        input("pin", "key-1234-abcd", { sensitivity: "redacted" }),
        input("login", "cred_000000000000000001", {
          workflow_parameter_type: "credential_id",
        }),
        input("p_credential", { username: "u@example.com", password: "pw-9" }),
        input("legacy", "old-value", null),
      ],
      selectedBlock: selected,
      outputSections: new Set(["each_invoice", "get_status"]),
    };
    const target = (reference: string) => resolvePillTarget(reference, scope);
    for (const key of ["vendor", "login"]) {
      expect(target(key)).toEqual({ view: "inputs", key, path: [] });
    }
    expect(target("vendor | upper")).toEqual({
      view: "inputs",
      key: "vendor",
      path: [],
    });
    expect(target("config.region['code']")).toEqual({
      view: "inputs",
      key: "config",
      path: ["region", "code"],
    });
    expect(target("extract_invoice.output.total")).toEqual({
      view: "outputs",
      blockId: "wrb_extract",
      path: [
        "each_invoice",
        "Iteration 2",
        "extract_invoice",
        "extracted_information",
        "total",
      ],
    });
    for (const reference of [
      "extract_invoice_output.downloaded_files[0].url",
      "extract_invoice_output.downloaded_files.0.url",
    ]) {
      expect(target(reference)).toMatchObject({
        path: [
          "each_invoice",
          "Iteration 2",
          "extract_invoice",
          "downloaded_files",
          0,
          "url",
        ],
      });
    }
    expect(target("get_status_output")).toEqual({
      view: "outputs",
      blockId: "wrb_get_status",
      path: ["get_status"],
    });
    expect(target("current_item.id")).toEqual({
      view: "outputs",
      blockId: null,
      path: ["each_invoice", "Iteration 2"],
    });
    for (const reference of [
      "api_key",
      "pin | upper",
      "legacy",
      "extract_invoice_output.token",
      "p_aws_secret.password",
      "workflow_run_id",
      "not_yet_output",
      "1 + 2",
    ]) {
      expect(target(reference)).toBeNull();
    }
    expect(
      resolvePillTarget("extract_invoice.output.total", {
        ...scope,
        outputSections: new Set(),
      }),
    ).toBeNull();
    const resolve = (reference: string) =>
      resolveVariableRunValue(reference, scope);
    const shown = (reference: string) => {
      const resolution = resolve(reference);
      return resolution.kind === "value" ? resolution.text : resolution;
    };
    expect(shown("vendor")).toBe("Acme Supply");
    expect(shown("- vendor -")).toBe("Acme Supply");
    expect(resolve("-vendor")).toEqual({ kind: "none" });
    expect(shown("config.region['code']")).toBe("us-east");
    expect(shown("extract_invoice_output.extracted_information.total")).toBe(
      "12",
    );
    expect(shown("extract_invoice.output.total")).toBe("12");
    expect(shown("extract_invoice_output.downloaded_files")).toContain(
      "invoice.pdf",
    );
    expect(resolve("extract_invoice_output.page")).toMatchObject({
      kind: "value",
      note: expect.any(String),
    });
    expect(shown("get_status_output")).toBe("approved");
    expect(shown("get_status")).toBe("approved");
    expect(shown("get_status_output.value")).toBe("approved");
    expect(resolve("get_hold_reason_output")).toMatchObject({
      text: JSON.stringify({ value: "missing receipt" }, null, 2),
      mono: true,
    });
    expect(shown("current_item.id")).toBe("inv-2");
    expect(shown("current_index")).toBe("1");
    expect(shown("workflow_run_id")).toBe("wr_1");
    for (const [reference, id] of [
      ["login", "cred_000000000000000001"],
      ["p_credential.password", "cred_000000000000000001"],
      [
        "p_bitwarden_login_credential.username",
        "00000000-0000-0000-0000-000000000001",
      ],
      ["p_onepassword.password", "op_item_000000000000000001"],
    ]) {
      expect(resolve(reference!)).toEqual({ kind: "credential", ids: [id] });
    }
    expect(resolve("p_pool.password")).toEqual({
      kind: "credential",
      ids: ["cred_000000000000000002", "cred_000000000000000003"],
    });
    expect(resolve("p_blanked.password")).toMatchObject({ kind: "hidden" });
    expect(resolve("p_fallback.username")).toEqual({
      kind: "credential",
      ids: ["cred_000000000000000001", "cred_000000000000000004"],
    });
    for (const reference of [
      "api_key",
      "pin",
      "legacy",
      "extract_invoice_output.token",
      "extract_invoice_output.session",
      "extract_invoice_output.child",
      "extract_invoice_output.note",
      "extract_invoice_output",
      "get_code_output",
      "p_aws_secret | trim",
      ...scope.definitionParameters
        .filter(
          ({ key }) =>
            ![
              "p_credential",
              "p_bitwarden_login_credential",
              "p_onepassword",
              "p_pool",
              "p_fallback",
            ].includes(key),
        )
        .map(({ key }) => `${key}.password`),
    ]) {
      const resolution = resolve(reference);
      expect(resolution).toMatchObject({ kind: "hidden" });
      expect(JSON.stringify(resolution)).not.toMatch(
        /cred_0|key-1234|old-value|pw-9|placeholder_|\*\*\*\*\*|REDACTED_SECRET/,
      );
    }
    expect(resolve("p_credential.password | default('')")).toEqual({
      kind: "credential",
      ids: ["cred_000000000000000001"],
    });
    expect(resolve("vendor | upper")).toEqual({
      kind: "expression",
      input: {
        key: "vendor",
        resolution: {
          kind: "value",
          text: "Acme Supply",
          mono: false,
          note: null,
        },
      },
    });
    expect(resolve("not_yet_output")).toEqual({ kind: "none" });
    expect(resolve("extract_invoice_output.total + 1")).toEqual({
      kind: "none",
    });
    for (const reference of [
      "current_date",
      "workflow_run_outputs",
      "loop.index",
      "vendr",
      "config.missing",
    ]) {
      expect(resolve(reference)).toEqual({ kind: "none" });
    }
    expect(
      resolveVariableRunValue("vendor", {
        ...scope,
        selectedBlock: { ...selected, workflow_run_id: "wr_child" },
      }),
    ).toMatchObject({ kind: "missing" });
    render(
      <MemoryRouter>
        <RunValueSourcesContext.Provider
          value={{ ...scope, activeItem: selected }}
        >
          <RunBlockCard
            activeItem={selected}
            timeline={scope.timeline}
            runFinalized
            runParameters={scope.inputs}
            definitionBlocks={[
              {
                block_type: "navigation",
                label: "fill_form",
                navigation_goal:
                  "Pay {{ extract_invoice_output.extracted_information.total }} with {{ pin }} as {{ p_credential.password }} or {{ p_pool.password }} or {{ p_fallback.username }} after {{ not_yet_output }} and {{ loop.index }}",
              } as unknown as WorkflowBlock,
            ]}
          />
        </RunValueSourcesContext.Provider>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Prompt" }));
    fireEvent.focus(
      screen.getByText("extract_invoice_output.extracted_information.total")
        .parentElement!,
    );
    expect(screen.getAllByText("Value in this run").length).toBeGreaterThan(0);
    expect(screen.getAllByText("12").length).toBeGreaterThan(0);
    fireEvent.focus(screen.getByText("pin").parentElement!);
    expect(screen.getAllByText("Hidden").length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toContain("key-1234-abcd");
    fireEvent.focus(screen.getByText("p_credential.password").parentElement!);
    expect(screen.getAllByText("Credential ID").length).toBeGreaterThan(0);
    expect(
      screen.getAllByText("cred_000000000000000001").length,
    ).toBeGreaterThan(0);
    expect(document.body.textContent).not.toMatch(/pw-9|u@example\.com/);
    for (const [reference, ids] of [
      [
        "p_pool.password",
        ["cred_000000000000000002", "cred_000000000000000003"],
      ],
      [
        "p_fallback.username",
        ["cred_000000000000000001", "cred_000000000000000004"],
      ],
    ] as const) {
      fireEvent.focus(screen.getByText(reference).parentElement!);
      expect(
        screen.getAllByText("Configured credentials").length,
      ).toBeGreaterThan(0);
      for (const id of ids) {
        expect(screen.getAllByText(id).length).toBeGreaterThan(0);
      }
      expect(document.body.textContent).not.toMatch(/pw-9|u@example\.com/);
    }
    expect(screen.queryByRole("tooltip")).not.toBeNull();
    fireEvent.blur(screen.getByText("p_fallback.username").parentElement!);
    expect(screen.queryByRole("tooltip")).toBeNull();
    for (const reference of ["not_yet_output", "loop.index"]) {
      const pill = screen.getByText(reference).parentElement!;
      expect(pill.getAttribute("tabindex")).toBeNull();
      fireEvent.focus(pill);
      fireEvent.pointerMove(pill);
      expect(screen.queryByRole("tooltip")).toBeNull();
    }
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
