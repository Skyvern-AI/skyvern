import { afterEach, describe, expect, test } from "vitest";

import { outputRowsForKey } from "../mappedOutputRows";
import { appRows, matchingAppActions } from "../../panels/appLibrary";
import { queryClient } from "@/api/QueryClient";
import {
  blockRunErrors,
  createNode,
  getWorkflowErrors,
} from "../../workflowEditorUtils";
import {
  builtInBlockFor,
  fieldLabel,
  fieldSchema,
  type IntegrationActionNode,
  type IntegrationCatalogEntryWithActions,
} from "./types";
import { validateIntegrationActionNode } from "./validate";

const sendEmail = (needs: string[]) => ({
  id: "send_email",
  name: "Send email",
  description: "Send an email",
  needs,
  inputs: {
    type: "object",
    properties: {
      to: { type: "string", title: "To" },
      priority: { type: "integer" },
      headers: {
        anyOf: [{ type: "object" }, { type: "null" }],
        default: null,
      },
      body_format: { type: "string", enum: ["text", "html"], default: "text" },
      email_client: { const: "gmail", default: "gmail" },
    },
    required: ["to", "email_client"],
  },
});

const catalog: IntegrationCatalogEntryWithActions[] = [
  {
    id: "outlook",
    name: "Outlook",
    status: "live",
    oauthProvider: "microsoft",
    actions: [sendEmail(["Mail.Send"])],
  },
  {
    id: "gmail",
    name: "Gmail",
    status: "live",
    oauthProvider: "google",
    actions: [
      sendEmail(["gmail.send"]),
      { id: "read_inbox", name: "Read inbox", description: "", inputs: {} },
      {
        id: "archive_email",
        name: "Archive email",
        description: "",
        inputs: { properties: { credential_source: { const: "nango" } } },
      },
    ],
    triggers: [{ id: "new_email", name: "New email" }],
  },
  {
    id: "powerbi",
    name: "Power BI",
    status: "live",
    credentialBackend: "nango",
    actions: [sendEmail([])],
  },
  {
    id: "notion",
    name: "Notion",
    status: "comingSoon",
    actions: [sendEmail([])],
  },
];

function actionNode(
  data: Partial<IntegrationActionNode["data"]>,
): IntegrationActionNode {
  const node = createNode({ id: "n1" }, "integrationAction", "send");
  if (node.type !== "integrationAction") throw new Error("wrong node type");
  return { ...node, data: { ...node.data, ...data } };
}

describe("integration action library and validation", () => {
  afterEach(() => queryClient.clear());

  test("lists live apps, finds actions, and presets only fields each block has", () => {
    const rows = appRows(catalog, (entry) => entry.id === "gmail");
    expect(rows.map((row) => row.entry.id)).toEqual([
      "gmail",
      "outlook",
      "powerbi",
    ]);
    expect(
      matchingAppActions(rows, "send email").map(
        ({ entry, action }) => `${entry.name}: ${action.name}`,
      ),
    ).toEqual([
      "Gmail: Send email",
      "Outlook: Send email",
      "Power BI: Send email",
    ]);
    expect(matchingAppActions(rows, "gmail inbox")).toHaveLength(1);
    expect(rows[0]?.entry.actions?.map((action) => action.id)).toEqual([
      "send_email",
      "read_inbox",
    ]);
    expect(matchingAppActions(rows, "archive")).toEqual([]);

    // Every catalog action that runs a block, with its pinned inputs (skyvern/forge/sdk/integrations/catalog.py).
    const blockAction = (runsVia: string, pins: Record<string, string>) => ({
      id: runsVia,
      name: runsVia,
      description: "",
      runsVia,
      inputs: {
        properties: Object.fromEntries(
          Object.entries(pins).map(([field, value]) => [
            field,
            { const: value },
          ]),
        ),
      },
    });
    const catalogBlockActions = [
      [
        blockAction("block:email_inbox", { email_client: "gmail" }),
        "emailInbox",
      ],
      [
        blockAction("block:email_inbox", { email_client: "outlook" }),
        "emailInbox",
      ],
      [
        blockAction("block:email_inbox", {
          email_client: "gmail",
          credential_source: "nango",
          organize_action: "archive",
        }),
        "emailInbox",
      ],
      [blockAction("block:send_email", { transport: "gmail" }), "sendEmail"],
      [
        blockAction("block:file_upload", { storage_type: "google_drive" }),
        "fileUpload",
      ],
      [
        blockAction("block:file_download", { download_target: "google_drive" }),
        "fileDownload",
      ],
      [blockAction("block:google_sheets_read", {}), "googleSheetsRead"],
      [blockAction("block:google_sheets_write", {}), "googleSheetsWrite"],
      [blockAction("block:powerbi_query", {}), "powerBIQuery"],
    ] as const;
    for (const [action, nodeType] of catalogBlockActions) {
      const builtIn = builtInBlockFor(action);
      expect(builtIn?.nodeType ?? null).toBe(nodeType);
      if (!builtIn) continue;
      const node = createNode({ id: "n1" }, builtIn.nodeType, "block");
      expect(Object.keys(node.data)).toEqual(
        expect.arrayContaining(Object.keys(builtIn.data)),
      );
    }
    const outputCatalog: IntegrationCatalogEntryWithActions[] = [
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
            inputs: { properties: { email_client: { const: "gmail" } } },
            outputs: { title: "Emails" },
          },
          {
            id: "send_email",
            name: "Send email",
            description: "",
            runsVia: "block:send_email",
            inputs: { properties: { transport: { const: "gmail" } } },
            outputs: {
              properties: { provider_message_id: { title: "Message ID" } },
            },
          },
        ],
      },
      {
        id: "google_drive",
        name: "Google Drive",
        status: "live",
        actions: [
          {
            id: "upload_files",
            name: "Upload files",
            description: "",
            runsVia: "block:file_upload",
            inputs: { properties: { storage_type: { const: "google_drive" } } },
            outputs: { title: "Uploaded file links" },
          },
        ],
      },
    ];
    const inbox = createNode({ id: "inbox" }, "emailInbox", "inbox");
    const send = createNode({ id: "send" }, "sendEmail", "send");
    const upload = createNode({ id: "upload" }, "fileUpload", "upload");
    if (
      inbox.type !== "emailInbox" ||
      send.type !== "sendEmail" ||
      upload.type !== "fileUpload"
    )
      throw new Error("wrong node type");
    expect(
      outputRowsForKey("inbox_output", inbox, outputCatalog)[0]?.label,
    ).toBe("Emails");
    expect(
      outputRowsForKey(
        "send_output",
        { ...send, data: { ...send.data, transport: "gmail" } },
        outputCatalog,
      )[0]?.label,
    ).toBe("Message ID");
    expect(
      outputRowsForKey(
        "upload_output",
        { ...upload, data: { ...upload.data, storageType: "google_drive" } },
        outputCatalog,
      )[0]?.label,
    ).toBe("Uploaded file links");
    expect(outputRowsForKey("send_output", send, outputCatalog)[0]?.label).toBe(
      "send_output",
    );
  });

  test("flags a missing account, missing required inputs and bad typed text", () => {
    const node = actionNode({
      integrationId: "gmail",
      actionId: "send_email",
      inputs: { priority: "soon", headers: "{not json" },
    });
    expect(
      validateIntegrationActionNode(node, catalog, undefined, false),
    ).toEqual([
      "send: Gmail account is required.",
      "send: To is required.",
      "send: Priority must be a number.",
      "send: Headers is not valid JSON.",
    ]);

    const ok = actionNode({
      integrationId: "gmail",
      actionId: "send_email",
      connectionId: "goc_1",
      inputs: { to: "{{ trigger.email.from }}" },
    });
    expect(
      validateIntegrationActionNode(ok, catalog, undefined, false),
    ).toEqual([]);
    expect(
      validateIntegrationActionNode(ok, undefined, undefined, false),
    ).toEqual([]);
    expect(
      validateIntegrationActionNode(
        actionNode({ integrationId: "gmail" }),
        undefined,
        undefined,
        false,
      ),
    ).toEqual(["send: Action is required."]);
    const list = actionNode({
      ...ok.data,
      inputs: { ...ok.data.inputs, headers: [], priority: 1.5 },
    });
    const templated = actionNode({
      ...ok.data,
      inputs: { ...ok.data.inputs, priority: "{{ n }}" },
    });
    expect(
      validateIntegrationActionNode(templated, catalog, undefined, false),
    ).toEqual(["send: Priority is not text, so it cannot use a template."]);
    expect(
      validateIntegrationActionNode(list, catalog, undefined, false),
    ).toEqual([
      "send: Priority must be a whole number.",
      "send: Headers must be a JSON object.",
    ]);

    const storedSendAction = {
      id: "send_email",
      name: "Send email",
      description: "",
      runsVia: "block:send_email",
      inputs: {
        properties: {
          transport: { const: "gmail" },
          recipients: { type: "array" },
          subject: { type: "string" },
          body: { type: "string" },
        },
        required: ["recipients", "subject", "body"],
      },
    };
    const storedCatalog: IntegrationCatalogEntryWithActions[] = [
      {
        id: "gmail",
        name: "Gmail",
        status: "live",
        oauthProvider: "google",
        actions: [storedSendAction],
      },
    ];
    const storedSend = actionNode({
      integrationId: "gmail",
      actionId: "send_email",
      connectionId: "goc_1",
      inputs: { recipients: ["user@example.test"], subject: "", body: "" },
      storedAsEmailBlock: true,
      storedEmailAction: storedSendAction,
    });
    expect(
      validateIntegrationActionNode(storedSend, storedCatalog, undefined, true),
    ).toEqual([]);
    expect(
      validateIntegrationActionNode(
        {
          ...storedSend,
          data: { ...storedSend.data, storedAsEmailBlock: false },
        },
        storedCatalog,
        undefined,
        true,
      ),
    ).toEqual(["send: Subject is required.", "send: Body is required."]);
    queryClient.setQueryData(
      ["integrationCatalog", "stored_email_org"],
      storedCatalog,
    );
    expect(
      getWorkflowErrors([storedSend], "stored_email_org", true).filter(
        (error) => error.startsWith("send:"),
      ),
    ).toEqual([]);

    const driveAction = (
      id: string,
      name: string,
      credentialBackends: ("native" | "nango")[],
    ) => ({ id, name, description: "", inputs: {}, credentialBackends });
    const drive: IntegrationCatalogEntryWithActions[] = [
      {
        id: "google_drive",
        name: "Google Drive",
        status: "live",
        oauthProvider: "google",
        actions: [
          driveAction("list_folder", "List folder", ["native", "nango"]),
          driveAction("create_folder", "Create subfolder", ["native"]),
        ],
      },
    ];
    // Backends come from the loaded accounts; an id the editor has not loaded is never inferred.
    const accounts = new Map([
      ["acct_broker", "nango" as const],
      ["acct_native", "native" as const],
    ]);
    const driveErrors = (actionId: string, connectionId: string) =>
      validateIntegrationActionNode(
        actionNode({ integrationId: "google_drive", actionId, connectionId }),
        drive,
        accounts,
        false,
      );
    expect(driveErrors("create_folder", "acct_broker")).toEqual([
      "send: Connected Google Drive accounts do not support Create subfolder. Choose a native Google Drive account for this action.",
    ]);
    expect(driveErrors("list_folder", "acct_broker")).toEqual([]);
    expect(driveErrors("create_folder", "acct_native")).toEqual([]);
    expect(driveErrors("create_folder", "ngc_unknown")).toEqual([]);
    expect(
      validateIntegrationActionNode(
        actionNode({ ...ok.data, connectionId: "acct_broker" }),
        catalog,
        accounts,
        false,
      ),
    ).toEqual([]);

    const downloadCatalog: IntegrationCatalogEntryWithActions[] = [
      {
        ...drive[0]!,
        actions: [
          {
            id: "download_from_drive",
            name: "Download from Drive",
            description: "",
            inputs: {
              properties: { items: { type: "array", title: "Items" } },
              required: ["items"],
            },
          },
        ],
      },
    ];
    const download = actionNode({
      integrationId: "google_drive",
      actionId: "download_from_drive",
      connectionId: "acct_native",
      inputs: { items: [] },
    });
    expect(
      validateIntegrationActionNode(
        download,
        downloadCatalog,
        undefined,
        false,
      ),
    ).toEqual([]);
    expect(
      validateIntegrationActionNode(download, downloadCatalog, accounts, true),
    ).toEqual(["send: Items is required."]);
    expect(
      validateIntegrationActionNode(
        {
          ...download,
          data: { ...download.data, inputs: { items: ["file"] } },
        },
        downloadCatalog,
        accounts,
        true,
      ),
    ).toEqual([]);
    queryClient.setQueryData(
      ["integrationCatalog", "o_arrays"],
      downloadCatalog,
    );
    expect(getWorkflowErrors([download], "o_arrays", false)).toEqual([]);
    expect(getWorkflowErrors([download], "o_arrays", true)).toEqual([
      "send: Items is required.",
    ]);
    expect(blockRunErrors([download], "send", "o_arrays", true)).toEqual([
      "send: Items is required.",
    ]);
    const richCatalog: IntegrationCatalogEntryWithActions[] = [
      {
        ...catalog[1]!,
        actions: [
          {
            ...sendEmail(["gmail.send"]),
            inputs: {
              properties: {
                recipients: { type: "array", title: "Recipients" },
              },
              required: ["recipients"],
            },
          },
        ],
      },
    ];
    const rich = actionNode({ ...ok.data, inputs: { recipients: [] } });
    queryClient.setQueryData(["integrationCatalog", "o_rich"], richCatalog);
    expect(getWorkflowErrors([rich], "o_rich", false)).toEqual([]);
    expect(getWorkflowErrors([rich], "o_rich", true)).toEqual([
      "send: Recipients is required.",
    ]);
    expect(blockRunErrors([rich], "send", "o_rich", true)).toEqual([
      "send: Recipients is required.",
    ]);
    for (const extra of [
      { reply_to_message_id: "message-id" },
      { cc: ["cc@example.test"] },
      { bcc: ["bcc@example.test"] },
    ]) {
      const valid = {
        ...rich,
        data: { ...rich.data, inputs: { recipients: [], ...extra } },
      };
      expect(getWorkflowErrors([valid], "o_rich", true)).toEqual([]);
      expect(blockRunErrors([valid], "send", "o_rich", true)).toEqual([]);
      expect(
        validateIntegrationActionNode(valid, richCatalog, accounts, true),
      ).toEqual([]);
    }
    const outlookCatalog: IntegrationCatalogEntryWithActions[] = [
      { ...catalog[0]!, actions: richCatalog[0]!.actions },
    ];
    queryClient.setQueryData(
      ["integrationCatalog", "o_outlook"],
      outlookCatalog,
    );
    const outlookSend = actionNode({
      ...rich.data,
      integrationId: "outlook",
      connectionId: "moc_1",
      inputs: { recipients: [] },
    });
    for (const extra of [
      { cc: ["cc@example.test"] },
      { bcc: ["bcc@example.test"] },
    ]) {
      const valid = {
        ...outlookSend,
        data: { ...outlookSend.data, inputs: { recipients: [], ...extra } },
      };
      expect(
        validateIntegrationActionNode(valid, outlookCatalog, accounts, true),
      ).toEqual([]);
      expect(getWorkflowErrors([valid], "o_outlook", true)).toEqual([]);
      expect(blockRunErrors([valid], "send", "o_outlook", true)).toEqual([]);
    }
    expect(
      validateIntegrationActionNode(
        outlookSend,
        outlookCatalog,
        accounts,
        true,
      ),
    ).toEqual(["send: Recipients is required."]);
    expect(
      validateIntegrationActionNode(
        {
          ...outlookSend,
          data: {
            ...outlookSend.data,
            inputs: { recipients: [], reply_to_message_id: "id", cc: [" "] },
          },
        },
        outlookCatalog,
        accounts,
        true,
      ),
    ).toEqual(["send: Recipients is required."]);
    expect(
      validateIntegrationActionNode(
        outlookSend,
        outlookCatalog,
        accounts,
        false,
      ),
    ).toEqual([]);
    const blanks = {
      ...rich,
      data: {
        ...rich.data,
        inputs: {
          recipients: [],
          reply_to_message_id: " ",
          cc: [" "],
          bcc: [],
        },
      },
    };
    expect(getWorkflowErrors([blanks], "o_rich", true)).toEqual([
      "send: Recipients is required.",
    ]);
    expect(
      validateIntegrationActionNode(
        {
          ...rich,
          data: {
            ...rich.data,
            inputs: { recipients: ["person@example.test"] },
          },
        },
        richCatalog,
        accounts,
        true,
      ),
    ).toEqual([]);
  });

  test("flattens pydantic optional and $ref fields to their real type", () => {
    const schema = fieldSchema(
      {
        anyOf: [{ $ref: "#/$defs/Mode" }, { type: "null" }],
        title: "Mode",
        default: null,
      },
      { Mode: { type: "string", enum: ["append", "update"] } },
    );
    expect(schema).toMatchObject({
      type: "string",
      enum: ["append", "update"],
      title: "Mode",
    });
    const bare = fieldSchema(
      { $ref: "#/$defs/BodyFormat", default: "text" },
      { BodyFormat: { title: "BodyFormat", type: "string", enum: ["text"] } },
    );
    expect(fieldLabel("body_format", bare)).toBe("Body format");
  });

  test("save validation uses only the active org's cached catalog", () => {
    queryClient.setQueryData(["integrationCatalog", "o_a"], catalog);
    queryClient.setQueryData(["integrationCatalog", "o_b"], []);
    const node = actionNode({
      integrationId: "gmail",
      actionId: "send_email",
      connectionId: "goc_1",
    });
    const ownErrors = (orgId?: string) =>
      getWorkflowErrors([node], orgId, false).filter((e) =>
        e.startsWith("send:"),
      );

    expect(ownErrors("o_a")).toEqual(["send: To is required."]);
    expect(ownErrors("o_b")).toEqual([]);
    expect(ownErrors("o_c")).toEqual([]);
  });
});
