import { QueryClient } from "@tanstack/react-query";
import type { Edge } from "@xyflow/react";
import { describe, expect, test } from "vitest";

import { ProxyLocation, RunEngine } from "@/api/types";

import { isWorkflowBlockNode, type AppNode } from "./nodes";
import type { CodeBlockNodeData } from "./nodes/CodeBlockNode/types";
import { outlookActionUpdate } from "./nodes/EmailInboxNode/types";
import type { IntegrationCatalogEntryWithActions } from "./nodes/IntegrationActionNode/types";
import type {
  WorkflowApiResponse,
  WorkflowBlock,
  WorkflowSettings,
} from "../types/workflowTypes";
import {
  blockRunErrors,
  convert,
  createNode,
  getElements,
  getWorkflowBlocks,
  getWorkflowErrors,
  getUniqueLabelForExistingNode,
  goalTextEditPatch,
  keepUneditedBlockFields,
  pendingGoalChangesOf,
  removeKeyFromNodesParameterKeys,
  replaceJinjaReferenceInNodes,
  withGoalUndoRecordsFrom,
  workflowEffectiveDefaultEngine,
} from "./workflowEditorUtils";
import { removeJinjaReferenceFromNodes } from "./jinjaReferences";
import {
  newDocImageHandle,
  resolveDocImageHandle,
} from "./doc/docImageHandles";
import { collectKnownErrorCodes } from "./nodes/StartNode/retryPolicyUtils";
import { terminateNodeDefaultData } from "./nodes/TerminateNode/types";
import { createBranchCondition } from "./nodes/ConditionalNode/types";
import {
  insertionPoint,
  moveBlock,
  readChain,
  scopeOfNode,
} from "./doc/docGraphEdits";
import { shouldKeepExistingEdgeForInsertion } from "./workflowInsertion";
import { unshownDefinition } from "./workflowVersionFromSaveData";

function minimalTaskBlock(
  overrides: { engine?: RunEngine; engine_pinned?: boolean } = {},
) {
  return {
    block_type: "task",
    label: "b1",
    continue_on_failure: false,
    next_loop_on_failure: false,
    model: null,
    ignore_workflow_system_prompt: false,
    url: null,
    navigation_goal: null,
    data_extraction_goal: null,
    data_schema: null,
    error_code_mapping: null,
    complete_on_download: false,
    download_suffix: null,
    max_retries: null,
    max_steps_per_run: null,
    parameters: [],
    totp_identifier: null,
    totp_verification_url: null,
    disable_cache: false,
    complete_criterion: null,
    terminate_criterion: null,
    include_action_history_in_verification: false,
    ...overrides,
  } as unknown as WorkflowBlock;
}

const EMAIL_CATALOG: IntegrationCatalogEntryWithActions[] = [
  {
    id: "gmail",
    name: "Gmail",
    status: "live",
    actions: [
      {
        id: "read_inbox",
        name: "Read inbox",
        description: "",
        runsVia: "block:email_inbox",
        inputs: {
          properties: {
            email_client: { const: "gmail" },
            message_id: { type: "string" },
          },
        },
      },
      {
        id: "send_email",
        name: "Send email",
        description: "",
        runsVia: "block:send_email",
        inputs: {
          properties: {
            transport: { const: "gmail" },
            recipients: { type: "array" },
            reply_to_message_id: { type: "string" },
          },
        },
      },
    ],
  },
];

const SETTINGS: WorkflowSettings = {
  proxyLocation: ProxyLocation.Residential,
  webhookCallbackUrl: null,
  totpVerificationUrl: null,
  totpIdentifier: null,
  adaptiveCaching: false,
  generateScriptOnTerminal: false,
  persistBrowserSession: false,
  reuseBrowserSession: false,
  pinSavedSessionIp: false,
  browserProfileId: null,
  browserProfileKey: null,
  model: null,
  maxScreenshotScrolls: null,
  maxElapsedTimeMinutes: null,
  extraHttpHeaders: null,
  cdpConnectHeaders: null,
  runWith: "agent",
  codeVersion: null,
  scriptCacheKey: null,
  aiFallback: true,
  maskSecrets: false,
  runSequentially: false,
  sequentialKey: null,
  finallyBlockLabel: null,
  workflowSystemPrompt: null,
  errorCodeMapping: null,
  retryPolicy: null,
};

function codeBlock(goalNeedsRegeneration: boolean | null): AppNode {
  return {
    id: "cb1",
    type: "codeBlock",
    position: { x: 0, y: 0 },
    data: {
      debuggable: true,
      editable: true,
      label: "lookup_invoice",
      code: "print(1)",
      continueOnFailure: false,
      parameterKeys: [],
      errorCodeMapping: "null",
      prompt: "Download last month's invoice",
      steps: null,
      dataSchema: "null",
      userOwnedGoal: true,
      goalNeedsRegeneration,
      codeEditedByHand: null,
      totpVerificationUrl: null,
      model: null,
    },
  } as AppNode;
}

describe("getWorkflowErrors", () => {
  test("validates a new Terminate node without throwing", () => {
    const node = {
      id: "terminate-1",
      type: "terminate",
      position: { x: 0, y: 0 },
      data: { ...terminateNodeDefaultData, label: "Stop" },
    } as AppNode;

    expect(getWorkflowErrors([node], undefined, false)).toEqual([
      "Stop: Reason is required.",
    ]);
  });

  test("refuses to save a code block whose edited Goal has not been rebuilt into code", () => {
    const errors = getWorkflowErrors([codeBlock(true)], undefined, false);

    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain("lookup_invoice");
  });

  test("a rebuild flag on a Goal no person owns blocks nothing, as on the backend", () => {
    const apiAuthored = {
      ...codeBlock(true),
      data: { ...codeBlock(true).data, userOwnedGoal: null },
    } as AppNode;

    expect(getWorkflowErrors([apiAuthored], undefined, false)).toEqual([]);
  });

  test("a hand code edit holds no save and survives load, save and export", () => {
    const stored = {
      block_type: "code",
      label: "read_total",
      code: "return {'total': 1}",
      parameters: [],
      error_code_mapping: null,
      prompt: "Read the total",
      user_owned_goal: true,
      code_edited_by_hand: true,
      waits_for_page: true,
      continue_on_failure: false,
      next_loop_on_failure: false,
      model: null,
    } as unknown as WorkflowBlock;
    const { nodes, edges } = getElements([stored], SETTINGS, true);
    const source = {
      title: "Source",
      description: null,
      is_saved_task: false,
      status: null,
      run_with: "agent",
      workflow_definition: { parameters: [], blocks: [stored] },
    } as unknown as WorkflowApiResponse;

    expect(getWorkflowErrors(nodes, undefined, false)).toEqual([]);
    const [saved] = keepUneditedBlockFields(
      getWorkflowBlocks(nodes, edges),
      nodes,
      [stored],
    );
    expect(saved).toMatchObject({
      code_edited_by_hand: true,
      waits_for_page: true,
    });
    expect(convert(source).workflow_definition.blocks[0]).toMatchObject({
      code_edited_by_hand: true,
      waits_for_page: true,
    });
  });

  test("saves once the code has been rebuilt from the Goal", () => {
    expect(getWorkflowErrors([codeBlock(false)], undefined, false)).toEqual([]);
    expect(getWorkflowErrors([codeBlock(null)], undefined, false)).toEqual([]);
  });
});

describe("send email attachments", () => {
  test.each([
    ["an empty field", "", []],
    ["a blank field", "   ", []],
    ["stray commas", "a.pdf, , b.pdf,", ["a.pdf", "b.pdf"]],
    [
      "a template with a comma",
      '{{ files | join(",") }}, b.pdf',
      ['{{ files | join(",") }}', "b.pdf"],
    ],
  ])("%s saves only the real entries", (_, fileAttachments, expected) => {
    const node = createNode({ id: "n1" }, "sendEmail", "Notify");
    const edited = { ...node, data: { ...node.data, fileAttachments } };

    expect(getWorkflowBlocks([edited as AppNode], [])[0]).toMatchObject({
      file_attachments: expected,
    });
  });
});

test("Gmail message ids survive load, save and export", () => {
  const stored = [
    {
      block_type: "send_email",
      label: "reply",
      transport: "gmail",
      credential_id: "cred_1",
      sender: "",
      recipients: [],
      subject: "Re: invoice",
      body: "Thanks",
      file_attachments: [],
      reply_to_message_id: "{{ message_id }}",
      continue_on_failure: false,
      next_loop_on_failure: false,
      model: null,
    },
    {
      block_type: "email_inbox",
      label: "read",
      email_client: "gmail",
      credential_id: "cred_1",
      folder: "INBOX",
      prompt: "",
      sender: null,
      subject: null,
      newer_than_days: null,
      max_results: 25,
      include_body: true,
      download_attachments: false,
      message_id: "{{ message_id }}",
      parameters: [],
      continue_on_failure: false,
      next_loop_on_failure: false,
      model: null,
    },
  ] as unknown as Array<WorkflowBlock>;
  const { nodes, edges } = getElements(stored, SETTINGS, true);
  const source = {
    title: "Source",
    description: null,
    is_saved_task: false,
    status: null,
    run_with: "agent",
    workflow_definition: { parameters: [], blocks: stored },
  } as unknown as WorkflowApiResponse;
  const expected = [
    { reply_to_message_id: "{{ message_id }}" },
    { message_id: "{{ message_id }}" },
  ];

  expect(getWorkflowBlocks(nodes, edges)).toMatchObject(expected);
  expect(convert(source).workflow_definition.blocks).toMatchObject(expected);
  const shown = getElements(stored, SETTINGS, true, null, {
    emailProviderCatalog: EMAIL_CATALOG,
  });
  expect(
    shown.nodes.filter((node) => node.type === "integrationAction"),
  ).toHaveLength(2);
  expect(getWorkflowBlocks(shown.nodes, shown.edges)).toMatchObject(expected);
  const renamedCatalog = EMAIL_CATALOG.map((entry) => ({
    ...entry,
    actions: entry.actions?.map((action) => ({
      ...action,
      id: `renamed_${action.id}`,
    })),
  }));
  const renamed = getElements(stored, SETTINGS, true, null, {
    emailProviderCatalog: renamedCatalog,
  });
  expect(
    renamed.nodes
      .filter((node) => node.type === "integrationAction")
      .map((node) => node.data.actionId),
  ).toEqual(["renamed_send_email", "renamed_read_inbox"]);
  expect(getWorkflowBlocks(renamed.nodes, renamed.edges)).toMatchObject(
    expected,
  );

  const outlookCatalog: IntegrationCatalogEntryWithActions[] = [
    {
      id: "outlook",
      name: "Outlook",
      status: "live",
      actions: [
        {
          id: "send_email",
          name: "Send email",
          description: "",
          runsVia: "block:send_email",
          inputs: {
            properties: {
              transport: { const: "outlook" },
              recipients: { type: "array" },
              cc: { type: "array" },
              bcc: { type: "array" },
              subject: { type: "string" },
              body: { type: "string" },
              body_format: { type: "string" },
              file_attachments: { type: "array" },
            },
          },
        },
      ],
    },
  ];
  const outlookBlock = {
    block_type: "send_email",
    label: "notify",
    transport: "outlook",
    credential_id: "moc_1",
    sender: "",
    recipients: [],
    subject: "",
    body: "",
    file_attachments: [],
    continue_on_failure: false,
    next_loop_on_failure: false,
    model: null,
  } as unknown as WorkflowBlock;
  const opened = getElements([outlookBlock], SETTINGS, true, null, {
    emailProviderCatalog: outlookCatalog,
  });
  const outlookNode = opened.nodes.find(
    (node) => node.type === "integrationAction",
  );
  if (!outlookNode || outlookNode.type !== "integrationAction") {
    throw new Error("Outlook send action did not open");
  }
  const edited = opened.nodes.map((node) =>
    node.id === outlookNode.id
      ? {
          ...outlookNode,
          data: {
            ...outlookNode.data,
            connectionId: "moc_2",
            inputs: {
              recipients: ["to@example.test"],
              cc: ["cc@example.test"],
              bcc: ["bcc@example.test"],
              subject: "Status",
              body: "<p>Ready</p>",
              body_format: "html",
              file_attachments: ["report.pdf"],
            },
            storedEmailData: {
              ...outlookNode.data.storedEmailData,
              replyToMessageId: "stale-reply-id",
            },
          },
        }
      : node,
  ) as AppNode[];
  const saved = getWorkflowBlocks(edited, opened.edges);
  expect(saved).toHaveLength(1);
  expect(saved[0]).toMatchObject({
    block_type: "send_email",
    transport: "outlook",
    credential_id: "moc_2",
    recipients: ["to@example.test"],
    cc: ["cc@example.test"],
    bcc: ["bcc@example.test"],
    subject: "Status",
    body: "<p>Ready</p>",
    body_format: "html",
    file_attachments: ["report.pdf"],
  });
  expect(
    (saved[0] as unknown as { credential_source?: string }).credential_source ??
      "native",
  ).toBe("native");
  expect(saved[0]).not.toHaveProperty("reply_to_message_id");
  expect(Object.keys(saved[0]!).some((key) => key.includes("smtp"))).toBe(
    false,
  );
  const reloaded = getElements(
    saved as unknown as WorkflowBlock[],
    SETTINGS,
    true,
    null,
    {
      emailProviderCatalog: outlookCatalog,
    },
  );
  const reloadedOutlook = reloaded.nodes.find(
    (node) => node.type === "integrationAction",
  );
  expect(reloadedOutlook?.data).toMatchObject({
    integrationId: "outlook",
    actionId: "send_email",
    connectionId: "moc_2",
    inputs: {
      recipients: ["to@example.test"],
      cc: ["cc@example.test"],
      bcc: ["bcc@example.test"],
      body: "<p>Ready</p>",
      file_attachments: ["report.pdf"],
    },
  });
  expect(getWorkflowBlocks(reloaded.nodes, reloaded.edges)).toEqual(saved);
});

test("Inbox steps keep message IDs and triggered actions only in compatible modes", () => {
  const send = {
    block_type: "send_email",
    label: "send",
    transport: "gmail",
    credential_id: "cred_1",
    sender: "",
    recipients: ["a@example.com"],
    subject: "Hi",
    body: "Hi",
    file_attachments: [],
    continue_on_failure: false,
    next_loop_on_failure: false,
    model: null,
  };
  const read = {
    block_type: "email_inbox",
    label: "read",
    email_client: "gmail",
    credential_id: "cred_1",
    folder: "INBOX",
    prompt: "",
    max_results: 25,
    include_body: true,
    download_attachments: false,
    parameters: [],
    continue_on_failure: false,
    next_loop_on_failure: false,
    model: null,
  };
  const stored = [
    { ...send, label: "unset" },
    { ...read, label: "unset_read" },
    {
      ...send,
      label: "broker",
      credential_id: null,
      credential_source: "nango",
      connection_id: "conn_1",
      reply_to_message_id: "{{ email.id }}",
    },
    {
      ...read,
      label: "broker_read",
      credential_id: null,
      credential_source: "nango",
      connection_id: "conn_1",
      message_id: "{{ email.id }}",
    },
    {
      ...read,
      label: "outlook_sort",
      email_client: "outlook",
      credential_id: "moac_1",
      folder: null,
      organize_action: "archive",
      trigger_email: true,
    },
  ] as unknown as Array<WorkflowBlock>;
  const { nodes, edges } = getElements(stored, SETTINGS, true);
  const shown = getElements(stored, SETTINGS, true, null, {
    emailProviderCatalog: EMAIL_CATALOG,
  });
  expect(
    shown.nodes.find(
      (node) => node.type !== "nodeAdder" && node.data.label === "broker_read",
    )?.type,
  ).toBe("emailInbox");
  for (const blocks of [
    getWorkflowBlocks(nodes, edges),
    getWorkflowBlocks(shown.nodes, shown.edges),
  ]) {
    for (const block of blocks) {
      expect(block).not.toHaveProperty("reply_to_message_id");
      expect(block).not.toHaveProperty("message_id");
    }
    expect(blocks.find((block) => block.label === "broker_read")).toMatchObject(
      { credential_source: "nango", connection_id: "conn_1" },
    );
    // Its folder is the one that the trigger watches, so the editor must not name the inbox.
    expect(
      blocks.find((block) => block.label === "outlook_sort"),
    ).toMatchObject({
      organize_action: "archive",
      trigger_email: true,
      folder: "",
    });
  }

  const edited = nodes.map((node) =>
    node.type === "emailInbox" && node.data.label === "outlook_sort"
      ? {
          ...node,
          data: {
            ...node.data,
            ...outlookActionUpdate("read"),
            ...outlookActionUpdate("archive"),
          },
        }
      : node,
  );
  const saved = getWorkflowBlocks(edited, edges).find(
    (block) => block.label === "outlook_sort",
  );
  expect(saved).toMatchObject({ organize_action: "archive" });
  expect(saved).not.toHaveProperty("trigger_email");
});

// Bug: a first Goal on a block with working code could not be saved without rebuilding that code.
test("only a changed Goal holds Save for a rebuild: a first Goal describes the code already there", () => {
  const typeInBursts = (data: Partial<CodeBlockNodeData>, texts: string[]) =>
    texts.reduce<CodeBlockNodeData>(
      (current, text) => ({ ...current, ...goalTextEditPatch(current, text) }),
      { ...(codeBlock(null).data as CodeBlockNodeData), ...data },
    );
  const heldFor = (data: CodeBlockNodeData) =>
    pendingGoalChangesOf([{ ...codeBlock(null), data } as AppNode]).map(
      ({ goal, previousGoal }) => ({ goal, previousGoal }),
    );
  const noGoal = { prompt: null, userOwnedGoal: null };
  const handEdited = { ...noGoal, codeEditedByHand: true };

  const first = typeInBursts(handEdited, ["Download", "Download the invoice"]);
  expect(first).toMatchObject({
    prompt: "Download the invoice",
    userOwnedGoal: true,
    codeEditedByHand: false,
  });
  expect(heldFor(first)).toEqual([]);
  expect(typeInBursts(handEdited, ["Download", ""])).toMatchObject(handEdited);

  const unwritten = { ...noGoal, code: "# write your code here" };
  expect(heldFor(typeInBursts(unwritten, ["Download"]))).toHaveLength(1);

  const existing = { prompt: "Download the invoice" };
  const held = [{ goal: "Archive it", previousGoal: "Download the invoice" }];
  expect(heldFor(typeInBursts(existing, ["Archive it"]))).toEqual(held);
  expect(heldFor(typeInBursts(existing, ["", "Archive it"]))).toEqual(held);
});

describe("withGoalUndoRecordsFrom", () => {
  const edited = {
    ...codeBlock(true),
    data: {
      ...codeBlock(true).data,
      goalBeforeEdit: {
        prompt: "Download the latest statement",
        userOwnedGoal: null,
        goalNeedsRegeneration: null,
        codeEditedByHand: null,
      },
    },
  } as AppNode;

  test("a draft that keeps the unapplied Goal keeps its Undo", () => {
    const rebuilt = withGoalUndoRecordsFrom([edited], [codeBlock(true)]);

    expect(pendingGoalChangesOf(rebuilt)).toEqual([
      {
        label: "lookup_invoice",
        goal: "Download last month's invoice",
        previousGoal: "Download the latest statement",
      },
    ]);
  });

  test("a draft that applied the Goal, or changed its text, drops the Undo", () => {
    const applied = withGoalUndoRecordsFrom([edited], [codeBlock(false)]);
    const retyped = withGoalUndoRecordsFrom(
      [edited],
      [
        {
          ...codeBlock(true),
          data: { ...codeBlock(true).data, prompt: "Something else" },
        } as AppNode,
      ],
    );

    expect(pendingGoalChangesOf(applied)).toEqual([]);
    expect(pendingGoalChangesOf(retyped)[0]?.previousGoal).toBeNull();
  });
});

describe("blockRunErrors", () => {
  const otherBlock = {
    ...codeBlock(null),
    id: "cb2",
    data: { ...codeBlock(null).data, label: "send_report" },
  } as AppNode;

  test("a pending Goal on another block stops a single-block run", () => {
    const errors = blockRunErrors(
      [codeBlock(true), otherBlock],
      "send_report",
      undefined,
      false,
    );

    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain("lookup_invoice");
  });

  test("with no pending Goal, only the run block's own errors stop it", () => {
    expect(
      blockRunErrors(
        [codeBlock(false), otherBlock],
        "send_report",
        undefined,
        false,
      ),
    ).toEqual([]);
  });
});

describe("terminate block error code round trip", () => {
  function terminateBlock(errorCode: string | null | undefined) {
    return {
      block_type: "terminate",
      label: "stop",
      continue_on_failure: false,
      next_loop_on_failure: false,
      model: null,
      ignore_workflow_system_prompt: false,
      reason: "No account matches {{ account_number }}",
      ...(errorCode === undefined ? {} : { error_code: errorCode }),
    } as unknown as WorkflowBlock;
  }

  function loadAndSaveTerminate(errorCode: string | null | undefined) {
    const { nodes, edges } = getElements(
      [terminateBlock(errorCode)],
      SETTINGS,
      true,
    );
    return getWorkflowBlocks(nodes, edges)[0] as unknown as Record<
      string,
      unknown
    >;
  }

  test.each([
    ["a 128-character code", "A".repeat(128), null],
    ["surrounding whitespace", `  ${"A".repeat(128)}  `, null],
    ["an empty code", "   ", null],
    ["a 129-character code", "A".repeat(129), "128 characters"],
    ["a control character", "BAD\u0000CODE", "Unicode category-C"],
    ["a Unicode format character", "BAD\u200dCODE", "Unicode category-C"],
    ["a literal encoded code", "AUTH%3cab", "ASCII letters"],
    ["a literal code with separators", "A_B.C:D-E", null],
    ["a templated code", "AUTH_{{ outcome_code }}", null],
    [
      "a long statement template",
      `{% if ${"true and ".repeat(20)}true %}ACCOUNT_LOCKED{% endif %}`,
      null,
    ],
    [
      "a statement-templated code",
      "{% if locked %}ACCOUNT_LOCKED{% else %}ACCOUNT_MISSING{% endif %}",
      null,
    ],
    ["a comment-templated code", "{# note #}ACCOUNT_LOCKED", null],
  ])("validates %s before save", (_, code, expectedMessage) => {
    const { nodes } = getElements([terminateBlock(code)], SETTINGS, true);
    const errors = getWorkflowErrors(nodes, undefined, false);

    expect(errors.filter((error) => error.includes("Error Code"))).toEqual(
      expectedMessage ? [expect.stringContaining(expectedMessage)] : [],
    );
  });

  test("offers a Terminate code in the retry rule picker", () => {
    const { nodes } = getElements(
      [terminateBlock("ACCOUNT_NOT_FOUND")],
      SETTINGS,
      true,
    );

    expect(collectKnownErrorCodes(nodes)).toContain("ACCOUNT_NOT_FOUND");
  });

  test("does not offer unrendered Terminate templates in the retry picker", () => {
    const { nodes } = getElements(
      [
        terminateBlock("ACCOUNT_NOT_FOUND"),
        { ...terminateBlock("{{ outcome_code }}"), label: "stop_2" },
        { ...terminateBlock("AUTH_{{ outcome_code }}"), label: "stop_3" },
        { ...terminateBlock("{% if ok %}READY{% endif %}"), label: "stop_4" },
      ],
      SETTINGS,
      true,
    );

    expect(collectKnownErrorCodes(nodes)).toEqual(["ACCOUNT_NOT_FOUND"]);
  });

  test.each([
    ["a stored code", "ACCOUNT_NOT_FOUND", "ACCOUNT_NOT_FOUND"],
    ["a templated code", "{{ outcome_code }}", "{{ outcome_code }}"],
    ["a definition saved before the field existed", undefined, null],
    ["a cleared code", "", null],
    ["a whitespace-only code", "   ", null],
  ])("%s loads and saves as %s", (_, stored, expected) => {
    expect(loadAndSaveTerminate(stored)).toMatchObject({
      block_type: "terminate",
      reason: "No account matches {{ account_number }}",
      error_code: expected,
    });
  });

  test("an export keeps the code and a definition without one exports null", () => {
    const source = {
      title: "Source",
      description: null,
      is_saved_task: false,
      status: null,
      run_with: "agent",
      workflow_definition: {
        parameters: [],
        blocks: [
          terminateBlock("ACCOUNT_NOT_FOUND"),
          { ...terminateBlock(undefined), label: "stop_2" },
        ],
      },
    } as unknown as WorkflowApiResponse;

    expect(
      convert(source).workflow_definition.blocks.map(
        (block) => (block as { error_code?: string | null }).error_code,
      ),
    ).toEqual(["ACCOUNT_NOT_FOUND", null]);
  });
});

describe("agent block load and save", () => {
  const dataSchema = {
    type: "object",
    properties: { plan_name: { type: "string" } },
    required: ["plan_name"],
  };
  const agentStepBlock = {
    block_type: "agent_step",
    label: "find_plan",
    continue_on_failure: false,
    next_loop_on_failure: false,
    model: null,
    ignore_workflow_system_prompt: false,
    prompt: "Find the plan for {{ account_number }}",
    data_schema: dataSchema,
    max_turns: 40,
    tools: ["http_request", "web_search"],
    error_code_mapping: { no_results: "No plan matches the account" },
    approved_destinations: { http_request: { url_hosts: ["api.example.com"] } },
    allow_open_destinations_after_private_read: true,
    parameters: [{ key: "account_number" }],
  } as unknown as WorkflowBlock;
  const savedFields = {
    label: "find_plan",
    block_type: "agent_step",
    prompt: "Find the plan for {{ account_number }}",
    data_schema: dataSchema,
    max_turns: 40,
    tools: ["http_request", "web_search"],
    error_code_mapping: { no_results: "No plan matches the account" },
    approved_destinations: { http_request: { url_hosts: ["api.example.com"] } },
    allow_open_destinations_after_private_read: true,
    parameter_keys: ["account_number"],
  };

  test("an existing block saves unchanged from the canvas and from an export", () => {
    const { nodes, edges } = getElements([agentStepBlock], SETTINGS, true);

    expect(getWorkflowErrors(nodes, undefined, false)).toEqual([]);
    expect(getWorkflowBlocks(nodes, edges)[0]).toMatchObject(savedFields);
    const source = {
      title: "Source",
      description: null,
      is_saved_task: false,
      status: null,
      run_with: "agent",
      workflow_definition: { parameters: [], blocks: [agentStepBlock] },
    } as unknown as WorkflowApiResponse;
    expect(convert(source).workflow_definition.blocks[0]).toMatchObject(
      savedFields,
    );
  });

  test("a new agent step starts with tools, and one saved with none blocks the save", () => {
    const error = "find_plan: Choose at least one tool.";
    const added = createNode({ id: "n1" }, "agentStep", "find_plan");
    const { nodes: listless } = getElements(
      [{ ...agentStepBlock, tools: null } as WorkflowBlock],
      SETTINGS,
      true,
    );

    expect(getWorkflowErrors([added], undefined, false)).not.toContain(error);
    expect(getWorkflowErrors(listless, undefined, false)).toContain(error);
  });

  test.each([
    ["a half-typed schema", { dataSchema: '{"type": "obj' }, "not valid JSON"],
    [
      "a non-object schema",
      { dataSchema: '{"type": "array"}' },
      '"type": "object"',
    ],
    ["an empty prompt", { prompt: "  " }, "Prompt is required."],
    [
      "half-typed error messages",
      { errorCodeMapping: '{"no_results": ' },
      "Error messages are not valid JSON",
    ],
  ])(
    "%s does not throw on serialize and blocks the save",
    (_, draft, message) => {
      const { nodes, edges } = getElements([agentStepBlock], SETTINGS, true);
      const edited = nodes.map((node) =>
        node.type === "agentStep"
          ? { ...node, data: { ...node.data, ...draft } }
          : node,
      ) as Array<AppNode>;

      expect(() => getWorkflowBlocks(edited, edges)).not.toThrow();
      expect(getWorkflowErrors(edited, undefined, false)).toEqual([
        expect.stringContaining(message),
      ]);
    },
  );
});

describe("editor save keeps unedited block fields", () => {
  const block = (label: string, fields: Record<string, unknown>) => ({
    label,
    continue_on_failure: false,
    next_loop_on_failure: false,
    model: null,
    parameters: [],
    ...fields,
  });
  const code = (label: string, next: string | null = null) =>
    block(label, {
      block_type: "code",
      code: `x = '${label}'`,
      next_block_label: next,
    });
  const branch = (
    expression: string | null,
    next: string,
    isDefault = false,
  ) => ({
    id: `${expression}-${next}`,
    criteria: expression
      ? { criteria_type: "jinja2_template", expression, description: null }
      : null,
    next_block_label: next,
    description: null,
    is_default: isDefault,
  });
  const workflow = (blocks: Array<unknown>, version = 2) =>
    ({
      proxy_location: ProxyLocation.Residential,
      workflow_definition: { version, parameters: [], blocks },
    }) as unknown as WorkflowApiResponse;
  const gateBranches = [
    branch("{{ a }}", "capture"),
    branch("{{ b }}", "verify"),
  ];
  const ticket = [
    block("login", {
      block_type: "login",
      title: "Log in to the site",
      url: "https://example.com",
      navigation_goal: "Log in",
      complete_criterion: null,
      terminate_criterion: null,
      complete_verification: false,
      skip_saved_profile: true,
      parameters: [{ key: "account" }],
      next_block_label: "gate",
    }),
    block("gate", {
      block_type: "conditional",
      next_block_label: null,
      branch_conditions: gateBranches,
    }),
    block("capture", {
      block_type: "extraction",
      title: "Capture the details",
      url: null,
      data_extraction_goal: "Get the heading",
      export_data_schema: null,
      next_block_label: null,
    }),
    { ...code("verify"), model: { model_name: "" }, waits_for_page: true },
  ];
  const nullEnds = workflow([
    code("start", "check"),
    block("check", {
      block_type: "conditional",
      next_block_label: "report",
      branch_conditions: [
        branch("{{ a }}", "a"),
        branch("{{ b }}", "b"),
        branch("{{ c }}", "c"),
      ],
    }),
    code("a"),
    code("b"),
    code("c"),
    code("report"),
  ]);
  type Edit = (node: AppNode) => AppNode;
  const editCode =
    (label: string): Edit =>
    (node) =>
      node.data.label === label
        ? ({ ...node, data: { ...node.data, code: "x = 'edited'" } } as AppNode)
        : node;
  const editData =
    (label: string, data: Record<string, unknown>): Edit =>
    (node) =>
      node.data.label === label
        ? ({ ...node, data: { ...node.data, ...data } } as AppNode)
        : node;
  // The branches editor adds a default branch on render to a conditional saved without one.
  const withRenderedDefault: Edit = (node) =>
    node.type === "conditional" && !node.data.branches.some((b) => b.is_default)
      ? ({
          ...node,
          data: {
            ...node.data,
            branches: [
              ...node.data.branches,
              createBranchCondition({ is_default: true }),
            ],
          },
        } as AppNode)
      : node;
  type Graph = { nodes: Array<AppNode>; edges: Array<Edge> };
  const unchanged: Edit = (node) => node;
  const nodeOf = (nodes: Array<AppNode>, label: string) =>
    nodes.find(
      (node) => isWorkflowBlockNode(node) && node.data.label === label,
    )!;
  // Adds a code block after `previous` the way Workspace.addNode does.
  const insertAfter =
    (previous: string, label: string) =>
    (graph: Graph): Graph => {
      const before = nodeOf(graph.nodes, previous);
      const scope = scopeOfNode(before);
      const index = readChain(graph, scope)!.ids.indexOf(before.id) + 1;
      const point = insertionPoint(graph, scope, index)!;
      const node = createNode(
        { id: label, parentId: point.parent },
        "codeBlock",
        label,
      );
      const branch = point.branch;
      const data = branch && {
        conditionalNodeId: branch.conditionalNodeId,
        conditionalBranchId: branch.branchId,
      };
      if (branch) {
        node.data = {
          ...node.data,
          ...data,
          conditionalLabel: branch.conditionalLabel,
          conditionalMergeLabel: branch.mergeLabel ?? null,
        };
      }
      return {
        nodes: [...graph.nodes, node],
        edges: [
          ...graph.edges.filter((edge) =>
            shouldKeepExistingEdgeForInsertion(edge, { ...point, branch }),
          ),
          { id: `${label}-in`, source: point.previous, target: label, data },
          { id: `${label}-out`, source: label, target: point.next, data },
        ],
      };
    };
  const moveToEndOf =
    (label: string, besideLabel: string) =>
    (graph: Graph): Graph => {
      const scope = scopeOfNode(nodeOf(graph.nodes, besideLabel));
      const end = readChain(graph, scope)!.ids.length;
      const moved = moveBlock(graph, nodeOf(graph.nodes, label).id, scope, end);
      return moved.kind === "ok" ? moved.graph : graph;
    };
  // The canvas is not rebuilt after a save, so it can hold an older version than the saved one.
  const save = (
    saved: WorkflowApiResponse,
    edit: Edit,
    canvas = saved,
    change = (graph: Graph) => graph,
  ) => {
    const loaded = getElements(
      canvas.workflow_definition.blocks,
      { ...SETTINGS, unshown: unshownDefinition(canvas.workflow_definition) },
      true,
    );
    const { nodes, edges } = change({
      nodes: loaded.nodes.map(withRenderedDefault).map(edit),
      edges: loaded.edges,
    });
    const blocks = keepUneditedBlockFields(
      getWorkflowBlocks(nodes, edges),
      nodes,
      saved.workflow_definition.blocks,
    );
    const byLabel: Record<string, Record<string, unknown>> = {};
    const index = (list: Array<unknown>) =>
      list.forEach((item) => {
        const built = item as Record<string, unknown>;
        byLabel[built.label as string] = built;
        if (Array.isArray(built.loop_blocks)) index(built.loop_blocks);
      });
    index(blocks);
    return byLabel;
  };

  test.each([
    {
      name: "only one code block edited",
      saved: workflow(ticket),
      edit: editCode("verify"),
      expected: {
        verify: { code: "x = 'edited'", model: null, waits_for_page: true },
        login: {
          title: "Log in to the site",
          complete_criterion: null,
          complete_verification: false,
          skip_saved_profile: true,
          parameter_keys: ["account"],
        },
        capture: {
          title: "Capture the details",
          url: null,
          export_data_schema: null,
        },
        gate: { branch_conditions: gateBranches },
      },
    },
    {
      name: "a second save after the branch ids changed",
      canvas: workflow(ticket),
      saved: workflow(
        ticket.map((saved) =>
          saved.label === "gate"
            ? {
                ...saved,
                branch_conditions: [
                  { ...branch("{{ a }}", "capture"), id: "new-1" },
                  { ...branch("{{ b }}", "verify"), id: "new-2" },
                ],
              }
            : saved,
        ),
      ),
      edit: editCode("verify"),
      expected: {
        gate: { branch_conditions: gateBranches },
      },
    },
    {
      name: "a canvas built from an unsaved draft",
      canvas: workflow(
        ticket.map((saved) =>
          saved.label === "login"
            ? {
                ...saved,
                skip_saved_profile: false,
                complete_verification: true,
              }
            : saved,
        ),
      ),
      saved: workflow(ticket),
      edit: editCode("verify"),
      expected: {
        login: { skip_saved_profile: false, complete_verification: true },
      },
    },
    {
      name: "export turned on over a null export schema",
      saved: workflow(ticket),
      edit: editData("capture", { exportEnabled: true }),
      expected: {
        capture: {
          export_enabled: true,
          export_data_schema: expect.anything(),
        },
      },
    },
    {
      name: "renaming the merge target an existing default branch points to",
      saved: workflow([
        block("gate", {
          block_type: "conditional",
          next_block_label: "finish",
          branch_conditions: [
            branch("{{ a }}", "work"),
            branch(null, "finish", true),
          ],
        }),
        code("work", "finish"),
        code("finish"),
      ]),
      edit: editData("finish", { label: "done" }),
      expected: {
        gate: {
          branch_conditions: [
            { next_block_label: "work" },
            { next_block_label: "done" },
          ],
        },
      },
    },
    {
      name: "a v1 chain linked by list order",
      saved: workflow([code("a"), code("b"), code("c")], 1),
      edit: editCode("c"),
      expected: {
        a: { next_block_label: "b" },
        b: { next_block_label: "c" },
        c: { code: "x = 'edited'" },
      },
    },
    {
      name: "a conditional inside a loop",
      saved: workflow([
        block("loop", {
          block_type: "for_loop",
          loop_over: null,
          loop_variable_reference: "{{ items }}",
          next_block_label: "after",
          loop_blocks: [
            block("check", {
              block_type: "conditional",
              next_loop_on_failure: true,
              next_block_label: null,
              branch_conditions: [branch("{{ a }}", "inner")],
            }),
            block("inner", {
              block_type: "extraction",
              title: "Read the row",
              url: null,
              data_extraction_goal: "Read it",
              next_block_label: null,
            }),
          ],
        }),
        code("after"),
      ]),
      edit: editCode("after"),
      expected: {
        check: { next_loop_on_failure: true },
        inner: { title: "Read the row", url: null },
      },
    },
    {
      name: "an unrelated edit keeps a branch's null last block",
      saved: nullEnds,
      edit: editCode("start"),
      expected: {
        a: { next_block_label: null },
        b: { next_block_label: null },
        c: { next_block_label: null },
      },
    },
    {
      name: "a block inserted before the merge keeps a branch's null last block",
      saved: nullEnds,
      edit: unchanged,
      change: insertAfter("check", "inserted"),
      expected: {
        check: { next_block_label: "inserted" },
        inserted: { next_block_label: "report" },
        a: { next_block_label: null },
      },
    },
    {
      name: "a block appended after a branch's null last block joins the merge",
      saved: nullEnds,
      edit: unchanged,
      change: insertAfter("a", "appended"),
      expected: {
        a: { next_block_label: "appended" },
        appended: { next_block_label: "report" },
        b: { next_block_label: null },
      },
    },
    {
      name: "a null last block moved to another branch joins the merge",
      saved: nullEnds,
      edit: unchanged,
      change: moveToEndOf("a", "b"),
      expected: {
        b: { next_block_label: "a" },
        a: { next_block_label: "report" },
        c: { next_block_label: null },
      },
    },
  ] as Array<{
    name: string;
    saved: WorkflowApiResponse;
    canvas?: WorkflowApiResponse;
    edit: Edit;
    change?: (graph: Graph) => Graph;
    expected: Record<string, Record<string, unknown>>;
  }>)("$name", ({ saved, edit, canvas, change, expected }) => {
    const byLabel = save(saved, edit, canvas, change);
    for (const [label, fields] of Object.entries(expected)) {
      expect(byLabel[label]).toMatchObject(fields);
    }
  });
});

function loadAndSave(
  stored: { engine?: RunEngine; engine_pinned?: boolean },
  effectiveDefaultEngine: RunEngine | null | undefined,
) {
  const { nodes, edges } = getElements(
    [minimalTaskBlock(stored)],
    SETTINGS,
    true,
    effectiveDefaultEngine,
  );
  const [saved] = getWorkflowBlocks(nodes, edges);
  const { engine, engine_pinned } = saved as {
    engine?: RunEngine | null;
    engine_pinned?: boolean;
  };
  return { engine, engine_pinned };
}

describe("block engine load and save", () => {
  test("a new block is Default and saves no engine", () => {
    const node = createNode({ id: "n1" }, "task", "My Task");

    expect(getWorkflowBlocks([node], [])[0]).toMatchObject({ engine: null });
  });

  const v1 = RunEngine.SkyvernV1;
  test.each([
    ["unset", {}, null, { engine: null }],
    [
      "an unmarked skyvern-1.0 on a routed workflow",
      { engine: v1 },
      null,
      { engine: null },
    ],
    [
      "a marked skyvern-1.0 on a routed workflow",
      { engine: v1, engine_pinned: true },
      null,
      { engine: v1, engine_pinned: true },
    ],
    [
      "skyvern-1.0 on a chosen-engine workflow",
      { engine: v1 },
      RunEngine.SkyvernV3,
      { engine: v1 },
    ],
    [
      "skyvern-1.0 when the workflow's default is unknown",
      { engine: v1 },
      undefined,
      { engine: v1 },
    ],
    [
      "skyvern-2.0",
      { engine: RunEngine.SkyvernV2 },
      null,
      { engine: RunEngine.SkyvernV2 },
    ],
    [
      "skyvern-3.0",
      { engine: RunEngine.SkyvernV3 },
      null,
      { engine: RunEngine.SkyvernV3 },
    ],
  ])(
    "%s round-trips through load and save",
    (_, stored, effective, expected) => {
      expect(loadAndSave(stored, effective)).toEqual(expected);
    },
  );

  test("a save response, which omits the workflow's default engine, shows an unmarked skyvern-1.0 as Default", () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["workflow", "wpid_old"], {
      workflow_permanent_id: "wpid_old",
      effective_default_engine: null,
    });
    const saveResponse = { workflow_permanent_id: "wpid_old" };

    expect(
      loadAndSave(
        { engine: v1 },
        workflowEffectiveDefaultEngine(saveResponse, queryClient),
      ),
    ).toEqual({ engine: null });
    expect(
      workflowEffectiveDefaultEngine(
        { ...saveResponse, effective_default_engine: RunEngine.SkyvernV3 },
        queryClient,
      ),
    ).toBe(RunEngine.SkyvernV3);
  });

  test("a copy drops a legacy skyvern-1.0 unless the source honours chosen engines or a person marked it; an export keeps it", () => {
    const source = {
      title: "Source",
      description: null,
      is_saved_task: false,
      status: null,
      run_with: "agent",
      workflow_definition: {
        parameters: [],
        blocks: [
          minimalTaskBlock({ engine: RunEngine.SkyvernV1 }),
          {
            ...minimalTaskBlock({ engine: RunEngine.SkyvernV3 }),
            label: "b2",
          },
          {
            ...minimalTaskBlock({
              engine: RunEngine.SkyvernV1,
              engine_pinned: true,
            }),
            label: "b3",
          },
        ],
      },
    } as unknown as WorkflowApiResponse;
    const engines = (request: ReturnType<typeof convert>) =>
      request.workflow_definition.blocks.map(
        (block) => (block as { engine?: RunEngine | null }).engine,
      );

    const copy = convert(source, { asNewWorkflow: true });
    expect(engines(copy)).toEqual([
      null,
      RunEngine.SkyvernV3,
      RunEngine.SkyvernV1,
    ]);
    expect(copy.workflow_definition.blocks[2]).toMatchObject({
      engine_pinned: true,
    });
    expect(copy.workflow_definition.blocks[0]).not.toHaveProperty(
      "engine_pinned",
    );
    expect(
      engines(
        convert(
          { ...source, effective_default_engine: RunEngine.SkyvernV3 },
          { asNewWorkflow: true },
        ),
      ),
    ).toEqual([RunEngine.SkyvernV1, RunEngine.SkyvernV3, RunEngine.SkyvernV1]);
    expect(engines(convert(source))).toEqual([
      RunEngine.SkyvernV1,
      RunEngine.SkyvernV3,
      RunEngine.SkyvernV1,
    ]);
  });
});

describe("block model override on save", () => {
  test("a new navigation block saves no model override", () => {
    const node = createNode({ id: "n1" }, "navigation", "Go to page");

    expect(getWorkflowBlocks([node], [])[0]).toMatchObject({ model: null });
  });

  test.each([
    ["an empty model name is dropped", { model_name: "" }, null],
    [
      "a chosen model is kept",
      { model_name: "gemini-3-flash" },
      { model_name: "gemini-3-flash" },
    ],
  ])("%s", (_name, stored, expected) => {
    const { nodes, edges } = getElements(
      [{ ...minimalTaskBlock(), model: stored } as WorkflowBlock],
      SETTINGS,
      true,
    );

    expect(getWorkflowBlocks(nodes, edges)[0]).toMatchObject({
      model: expected,
    });
  });
});

describe("FileDownloadBlock SFTP source round trip", () => {
  test("preserves source path and shared credentials for website downloads", () => {
    const sourceBlock = {
      block_type: "file_download",
      label: "read_report",
      continue_on_failure: false,
      next_loop_on_failure: false,
      url: null,
      title: "Read report",
      navigation_goal: "Read the report",
      error_code_mapping: null,
      parameters: [],
      download_target: "website",
      path: "{{ workflow_run_id }}",
      prompt: null,
      sftp_source_path: "/reports/report.csv",
      sftp_host: "sftp.example.test",
      sftp_port: 2222,
      sftp_username: "source_user",
      sftp_password: "source_password",
      sftp_private_key: "source_private_key",
      sftp_private_key_passphrase: "source_passphrase",
      sftp_host_key: "ssh-ed25519 AAAA",
    } as unknown as WorkflowBlock;

    const { nodes, edges } = getElements([sourceBlock], SETTINGS, true);
    const fileDownloadNode = nodes.find((node) => node.type === "fileDownload");
    expect(fileDownloadNode?.data).toMatchObject({
      sftpSourcePath: "/reports/report.csv",
      sftpHost: "sftp.example.test",
      sftpPort: "2222",
      sftpUsername: "source_user",
      sftpPassword: "source_password",
      sftpPrivateKey: "source_private_key",
      sftpPrivateKeyPassphrase: "source_passphrase",
      sftpHostKey: "ssh-ed25519 AAAA",
    });

    const savedFromNodes = getWorkflowBlocks(nodes, edges)[0];
    expect(savedFromNodes).toMatchObject({
      block_type: "file_download",
      sftp_source_path: "/reports/report.csv",
      sftp_host: "sftp.example.test",
      sftp_port: 2222,
      sftp_username: "source_user",
      sftp_password: "source_password",
      sftp_private_key: "source_private_key",
      sftp_private_key_passphrase: "source_passphrase",
      sftp_host_key: "ssh-ed25519 AAAA",
    });
    expect(savedFromNodes).not.toHaveProperty("sftp_remote_path");

    const exportedBlock = convert({
      workflow_definition: {
        version: 1,
        parameters: [],
        blocks: [sourceBlock],
      },
    } as unknown as WorkflowApiResponse).workflow_definition.blocks[0];
    expect(exportedBlock).toMatchObject({
      sftp_source_path: "/reports/report.csv",
      sftp_host: "sftp.example.test",
      sftp_port: 2222,
      sftp_username: "source_user",
      sftp_password: "source_password",
      sftp_private_key: "source_private_key",
      sftp_private_key_passphrase: "source_passphrase",
      sftp_host_key: "ssh-ed25519 AAAA",
    });
    expect(exportedBlock).not.toHaveProperty("sftp_remote_path");
  });
});

describe("replaceJinjaReferenceInNodes", () => {
  test("rename rewrites references inside a code block's code", () => {
    const [renamed] = replaceJinjaReferenceInNodes(
      [
        {
          id: "c",
          type: "codeBlock",
          position: { x: 0, y: 0 },
          data: {
            label: "Compute",
            code: "rows = {{ region | tojson }}\nprint(region)\n",
          },
        },
      ],
      "region",
      "area",
    );
    expect(renamed!.data.code).toBe(
      "rows = {{ area | tojson }}\nprint(region)\n",
    );
  });
});

describe("removeKeyFromNodesParameterKeys", () => {
  test("a block delete drops the declared output key and leaves the code unchanged", () => {
    const [saved] = removeKeyFromNodesParameterKeys(
      removeJinjaReferenceFromNodes(
        [
          {
            id: "c",
            type: "codeBlock",
            position: { x: 0, y: 0 },
            data: {
              label: "Pick",
              code: "first = Fetch_output[0]\n",
              parameterKeys: ["Fetch_output"],
            },
          },
        ],
        ["Fetch_output", "Fetch"],
      ),
      "Fetch_output",
    );
    expect(saved!.data).toMatchObject({
      code: "first = Fetch_output[0]\n",
      parameterKeys: [],
    });
  });
});

describe("block note metadata round trip", () => {
  test("no upload handle leaves a save: a finished one is sent as its file, the rest are left out", () => {
    const done = newDocImageHandle();
    const uploading = newDocImageHandle();
    resolveDocImageHandle(done, "file_done");
    const shots = (...ids: string[]) =>
      ids.map((file_id) => ({ file_id, caption: null, placement: "above" }));
    const { nodes, edges } = getElements(
      [
        {
          ...minimalTaskBlock(),
          label: "mixed",
          doc_images: shots("file_saved", uploading, done),
        },
        {
          ...minimalTaskBlock(),
          label: "uploading",
          doc_images: shots(uploading),
        },
        { ...minimalTaskBlock(), label: "empty", doc_images: [] },
      ] as WorkflowBlock[],
      SETTINGS,
      false,
    );
    const saved = getWorkflowBlocks(nodes, edges);
    const of = (label: string) => saved.find((b) => b.label === label)!;
    expect(of("mixed").doc_images).toEqual(shots("file_saved", "file_done"));
    expect(of("uploading")).not.toHaveProperty("doc_images");
    expect(of("empty").doc_images).toEqual([]);
    expect(JSON.stringify(saved)).not.toContain("pending_");
  });

  test("preserves notes and omits unset fields through graph serialization", () => {
    const noted = {
      ...minimalTaskBlock(),
      notes: "Read the saved plan first.",
      trailing_notes: "Stop after confirming the result.",
      description: "Only for the workflow author.",
      doc_images: [
        { file_id: "file_shot", caption: "Login page", placement: "above" },
      ],
      prompt_images: [
        { file_id: "file_ref", caption: null, placement: "block" },
      ],
    } as WorkflowBlock;
    const oldVersion = {
      ...minimalTaskBlock(),
      label: "old_version",
    } as WorkflowBlock;
    const { nodes, edges } = getElements([noted, oldVersion], SETTINGS, false);
    const saved = getWorkflowBlocks(nodes, edges);

    expect(saved.find((block) => block.label === "b1")).toMatchObject({
      notes: "Read the saved plan first.",
      trailing_notes: "Stop after confirming the result.",
      description: "Only for the workflow author.",
      doc_images: [
        { file_id: "file_shot", caption: "Login page", placement: "above" },
      ],
      prompt_images: [
        { file_id: "file_ref", caption: null, placement: "block" },
      ],
    });
    const savedOldVersion = saved.find(
      (block) => block.label === "old_version",
    );
    expect(savedOldVersion).toBeDefined();
    for (const key of [
      "notes",
      "trailing_notes",
      "description",
      "doc_images",
      "prompt_images",
    ] as const) {
      expect(savedOldVersion).not.toHaveProperty(key);
    }
  });

  test.each([
    [
      "for_loop",
      {
        block_type: "for_loop",
        loop_over: { key: "items" },
        loop_variable_reference: "item",
        complete_if_empty: false,
        data_schema: null,
      },
    ],
    [
      "while_loop",
      {
        block_type: "while_loop",
        condition: {
          criteria_type: "jinja2_template",
          expression: "{{ true }}",
          description: null,
        },
      },
    ],
  ])("preserves metadata on %s blocks", (_type, typeFields) => {
    const loop = {
      label: "loop",
      continue_on_failure: false,
      next_loop_on_failure: false,
      model: null,
      ignore_workflow_system_prompt: false,
      loop_blocks: [],
      notes: "Use the saved notes.",
      trailing_notes: "Finish after this loop.",
      description: "Loop description.",
      ...typeFields,
    } as unknown as WorkflowBlock;
    const { nodes, edges } = getElements([loop], SETTINGS, false);

    expect(getWorkflowBlocks(nodes, edges)[0]).toMatchObject({
      notes: "Use the saved notes.",
      trailing_notes: "Finish after this loop.",
      description: "Loop description.",
    });
  });

  test("preserves conditional note metadata through save and copy/export serialization", () => {
    const loopChild = {
      ...minimalTaskBlock(),
      label: "loop_child",
      notes: "Read the loop value.",
      trailing_notes: "Finish the loop step.",
      description: "Loop child description.",
    } as WorkflowBlock;
    const conditional = {
      block_type: "conditional",
      label: "branch",
      continue_on_failure: false,
      next_block_label: null,
      branch_conditions: [],
      notes: "Read the plan before evaluating this branch.",
      trailing_notes: "Confirm the selected path.",
      description: "Only for the workflow author.",
      model: null,
      ignore_workflow_system_prompt: false,
    } as unknown as WorkflowBlock;
    const loop = {
      block_type: "for_loop",
      label: "loop",
      continue_on_failure: false,
      next_block_label: null,
      loop_over: { key: "items" },
      loop_variable_reference: null,
      complete_if_empty: false,
      data_schema: null,
      loop_blocks: [loopChild],
      model: null,
      ignore_workflow_system_prompt: false,
    } as unknown as WorkflowBlock;
    const { nodes, edges } = getElements([conditional], SETTINGS, false);
    const copiedBlocks = convert({
      workflow_definition: {
        version: 1,
        parameters: [],
        blocks: [conditional, loop],
      },
    } as unknown as WorkflowApiResponse).workflow_definition.blocks;

    expect(getWorkflowBlocks(nodes, edges)[0]).toMatchObject({
      notes: "Read the plan before evaluating this branch.",
      trailing_notes: "Confirm the selected path.",
      description: "Only for the workflow author.",
    });
    const [copiedConditional, copiedLoop] = copiedBlocks;
    expect(copiedConditional).toMatchObject({
      notes: "Read the plan before evaluating this branch.",
      trailing_notes: "Confirm the selected path.",
      description: "Only for the workflow author.",
    });
    expect(copiedLoop?.block_type).toBe("for_loop");
    if (copiedLoop?.block_type === "for_loop") {
      expect(copiedLoop.loop_blocks[0]).toMatchObject({
        notes: "Read the loop value.",
        trailing_notes: "Finish the loop step.",
        description: "Loop child description.",
      });
    }
  });

  test("clears absent conditional note metadata when serializing a restored version", () => {
    const conditional = {
      block_type: "conditional",
      label: "branch",
      continue_on_failure: false,
      next_block_label: null,
      branch_conditions: [],
      model: null,
      ignore_workflow_system_prompt: false,
    } as unknown as WorkflowBlock;
    const { nodes, edges } = getElements([conditional], SETTINGS, false);

    const saved = getWorkflowBlocks(nodes, edges)[0];
    for (const key of ["notes", "trailing_notes", "description"] as const) {
      expect(saved).not.toHaveProperty(key);
    }
  });

  test("generated label suffixes skip workflow parameter output keys", () => {
    expect(
      getUniqueLabelForExistingNode(
        "email_inbox",
        ["email_inbox"],
        ["email_inbox_2_output"],
      ),
    ).toBe("email_inbox_3");
  });
});
