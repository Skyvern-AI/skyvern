import { useEdges, useNodes, useNodesData } from "@xyflow/react";

import { HelpTooltip } from "@/components/HelpTooltip";
import { WorkflowBlockInput } from "@/components/WorkflowBlockInput";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { CredentialSourceSelector } from "@/routes/workflows/components/CredentialSourceSelector";
import { useWorkflowScopeReadOnly } from "@/routes/workflows/editor/WorkflowScopeContext";
import {
  MicrosoftOAuthCredentialSelector,
  MICROSOFT_MAIL_REQUIRED_SCOPES,
} from "@/routes/workflows/components/MicrosoftOAuthCredentialSelector";

import { helpTooltips } from "../../helpContent";
import { useUpdate } from "../../useUpdate";
import { getAvailableOutputParameterKeys } from "../../workflowEditorUtils";
import { type AppNode } from "..";
import { ParametersMultiSelect } from "../TaskNode/ParametersMultiSelect";
import {
  emailInboxCredentialUpdate,
  TRIGGER_EMAIL_ID,
  type EmailClient,
  type EmailInboxNode,
  type EmailInboxNodeData,
} from "./types";

function parseNullablePositiveInteger(value: string): number | null {
  if (!value.trim()) {
    return null;
  }
  const parsed = Number.parseInt(value, 10);
  return Number.isNaN(parsed) ? null : parsed;
}

function parsePositiveInteger(value: string, fallback: number): number {
  const parsed = Number.parseInt(value, 10);
  return Number.isNaN(parsed) ? fallback : parsed;
}

function FieldLabel({
  field,
  label,
  fallback,
}: {
  field: keyof (typeof helpTooltips)["email_inbox"];
  label: string;
  fallback: string;
}) {
  return (
    <div className="flex gap-2">
      <Label className="text-xs text-tertiary-foreground">{label}</Label>
      <HelpTooltip content={helpTooltips["email_inbox"]?.[field] ?? fallback} />
    </div>
  );
}

type EmailInboxFieldsProps = {
  blockId: string;
  data: EmailInboxNodeData;
  update: (updates: Partial<EmailInboxNodeData>) => unknown;
};

function usesTriggerEmail(data: EmailInboxNodeData) {
  if (data.emailClient !== "gmail" || data.credentialSource === "nango") {
    return false;
  }
  return data.organizeAction
    ? data.triggerEmail
    : data.messageId === TRIGGER_EMAIL_ID;
}

function EmailInboxDataFields({
  blockId,
  data,
  update,
  showMessageId = true,
  showTriggerEmail = true,
}: EmailInboxFieldsProps & {
  showMessageId?: boolean;
  showTriggerEmail?: boolean;
}) {
  const isNango = data.credentialSource === "nango";
  const triggerEmail = usesTriggerEmail(data);
  return (
    <div className="space-y-3">
      {showTriggerEmail && data.emailClient === "gmail" && !isNango ? (
        <div className="flex items-center justify-between gap-2">
          <Label
            htmlFor={`${blockId}-trigger-email`}
            className="text-xs text-tertiary-foreground"
          >
            Use the email that started this agent
          </Label>
          <Switch
            id={`${blockId}-trigger-email`}
            checked={triggerEmail}
            disabled={!data.editable}
            onCheckedChange={(checked) =>
              update({
                ...(data.organizeAction
                  ? { triggerEmail: checked }
                  : { messageId: checked ? TRIGGER_EMAIL_ID : "" }),
                ...(checked
                  ? { sender: "", subject: "", newerThanDays: null }
                  : {}),
                // The folder field hides, and a hidden template there would still fail the save.
                ...(checked &&
                  data.organizeAction &&
                  data.organizeAction !== "move" && { folder: "" }),
              })
            }
          />
        </div>
      ) : null}
      {showMessageId &&
      data.emailClient === "gmail" &&
      !isNango &&
      !data.organizeAction &&
      !triggerEmail ? (
        <div className="space-y-2">
          <Label
            htmlFor={`${blockId}-message-id`}
            className="text-xs text-tertiary-foreground"
          >
            Message ID (optional)
          </Label>
          <WorkflowBlockInput
            id={`${blockId}-message-id`}
            name="messageId"
            nodeId={blockId}
            value={data.messageId}
            onChange={(value) => update({ messageId: value })}
            disabled={!data.editable}
            className="nopan text-xs"
          />
          <p className="text-xs text-muted-foreground">
            {
              "Fetches only this email instead of searching. In an agent started by a Gmail trigger, use {{ email.id }}."
            }
          </p>
        </div>
      ) : null}
      {triggerEmail && data.organizeAction !== "move" ? null : (
        <div className="space-y-2">
          <FieldLabel
            field="folder"
            label="Folder"
            fallback="Gmail label e.g. INBOX / Outlook folder e.g. inbox."
          />
          <WorkflowBlockInputTextarea
            name="folder"
            nodeId={blockId}
            onChange={(next) => update({ folder: next })}
            value={data.folder}
            placeholder="INBOX"
            className="nopan text-xs"
          />
        </div>
      )}

      <div className="space-y-2">
        <FieldLabel
          field="prompt"
          label="Match prompt"
          fallback="Describe which emails to keep. Leave blank to keep all."
        />
        <WorkflowBlockInputTextarea
          name="prompt"
          nodeId={blockId}
          onChange={(next) => update({ prompt: next })}
          value={data.prompt}
          placeholder="Describe which emails to keep. Leave blank to keep all."
          className="nopan text-xs"
        />
      </div>
    </div>
  );
}

function EmailInboxFilterFields({
  blockId,
  data,
  update,
  showReadOptions = true,
}: EmailInboxFieldsProps & { showReadOptions?: boolean }) {
  const searches = !usesTriggerEmail(data);
  return (
    <div className="space-y-3">
      {searches ? (
        <>
          <div className="space-y-2">
            <FieldLabel
              field="sender"
              label="Sender"
              fallback="Only include emails from this sender."
            />
            <WorkflowBlockInputTextarea
              name="sender"
              nodeId={blockId}
              onChange={(next) => update({ sender: next })}
              value={data.sender}
              placeholder="sender@example.com"
              className="nopan text-xs"
            />
          </div>

          <div className="space-y-2">
            <FieldLabel
              field="subject"
              label="Subject"
              fallback="Only include emails matching this subject."
            />
            <WorkflowBlockInputTextarea
              name="subject"
              nodeId={blockId}
              onChange={(next) => update({ subject: next })}
              value={data.subject}
              placeholder="Subject contains..."
              className="nopan text-xs"
            />
          </div>

          <div className="space-y-2">
            <FieldLabel
              field="newerThanDays"
              label="Newer Than Days"
              fallback="Only include emails newer than this many days."
            />
            <Input
              type="number"
              min={1}
              value={data.newerThanDays ?? ""}
              onChange={(event) =>
                update({
                  newerThanDays: parseNullablePositiveInteger(
                    event.currentTarget.value,
                  ),
                })
              }
              placeholder="Any age"
              className="nopan text-xs"
            />
          </div>
        </>
      ) : null}

      <div className="space-y-2">
        <FieldLabel
          field="maxResults"
          label="Max Results"
          fallback="Maximum number of emails to return."
        />
        <Input
          type="number"
          min={1}
          value={data.maxResults}
          onChange={(event) =>
            update({
              maxResults: parsePositiveInteger(
                event.currentTarget.value,
                data.maxResults,
              ),
            })
          }
          className="nopan text-xs"
        />
      </div>

      {showReadOptions ? (
        <>
          <div className="flex items-center justify-between">
            <FieldLabel
              field="includeBody"
              label="Include Body"
              fallback="Include email body text in matching results."
            />
            <Switch
              checked={data.includeBody}
              onCheckedChange={(checked) => update({ includeBody: checked })}
            />
          </div>

          <div className="flex items-center justify-between">
            <FieldLabel
              field="downloadAttachments"
              label="Download Attachments"
              fallback="Download non-inline attachments from matched emails for downstream blocks."
            />
            <Switch
              aria-label="Download Attachments"
              checked={data.downloadAttachments}
              onCheckedChange={(checked) =>
                update({ downloadAttachments: checked })
              }
            />
          </div>
        </>
      ) : null}
    </div>
  );
}

function EmailInboxEditor({ blockId }: { blockId: string }) {
  const nodeSlice = useNodesData<EmailInboxNode>(blockId);
  if (!nodeSlice || nodeSlice.type !== "emailInbox") {
    return null;
  }
  return <EmailInboxEditorBody blockId={blockId} data={nodeSlice.data} />;
}

function EmailInboxEditorBody({
  blockId,
  data,
}: {
  blockId: string;
  data: EmailInboxNodeData;
}) {
  const { editable } = data;
  const readOnly = useWorkflowScopeReadOnly();
  const isNango = data.credentialSource === "nango";
  const update = useUpdate<EmailInboxNodeData>({ id: blockId, editable });
  const nodes = useNodes<AppNode>();
  const edges = useEdges();
  const outputParameterKeys = getAvailableOutputParameterKeys(
    nodes,
    edges,
    blockId,
  );

  // A message ID belongs to one mailbox, so it does not survive a client or connection change.
  const clearMessageId =
    data.messageId && data.messageId !== TRIGGER_EMAIL_ID
      ? { messageId: "" }
      : {};
  const leaveNativeGmail = {
    ...(data.triggerEmail ? { triggerEmail: false } : {}),
    ...(data.messageId ? { messageId: "" } : {}),
  };

  const updateEmailClient = (emailClient: EmailClient) => {
    update({
      emailClient,
      credentialId: "",
      credentialSource: "native",
      connectionId: "",
      ...leaveNativeGmail,
    });
  };

  const updateCredentialId = (
    credentialId: string,
    extra: Partial<EmailInboxNodeData> = {},
  ) => {
    update({ ...emailInboxCredentialUpdate(data, credentialId), ...extra });
  };

  return (
    <div data-testid="email-inbox-block-form" className="space-y-4">
      <div className="space-y-3">
        <div className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
          Connection
        </div>

        <div className="space-y-2">
          <FieldLabel
            field="emailClient"
            label="Inbox"
            fallback="The email provider to read from."
          />
          <Select
            value={data.emailClient}
            onValueChange={(value) => updateEmailClient(value as EmailClient)}
          >
            <SelectTrigger className="nopan text-xs">
              <SelectValue placeholder="Select an email client" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="gmail">Gmail</SelectItem>
              <SelectItem value="outlook">Outlook</SelectItem>
            </SelectContent>
          </Select>
        </div>

        <div className="space-y-2">
          <FieldLabel
            field="credentialId"
            label={
              data.emailClient === "gmail" ? "Gmail account" : "Outlook account"
            }
            fallback="The connected account used to read email."
          />
          {data.emailClient === "gmail" ? (
            <CredentialSourceSelector
              provider="gmail"
              purpose={data.organizeAction ? "organize" : "read"}
              nodeId={blockId}
              credentialId={data.credentialId}
              credentialSource={data.credentialSource ?? "native"}
              connectionId={data.connectionId ?? ""}
              disabled={!editable || readOnly}
              onChange={(credentialSource, id) => {
                if (credentialSource === "native") {
                  updateCredentialId(id, {
                    ...(data.credentialSource === "nango" || data.connectionId
                      ? { credentialSource: "native", connectionId: "" }
                      : {}),
                    ...(id !== data.credentialId ? clearMessageId : {}),
                  });
                } else {
                  update({
                    credentialSource,
                    connectionId: id,
                    credentialId: "",
                    ...leaveNativeGmail,
                  });
                }
              }}
            />
          ) : (
            <MicrosoftOAuthCredentialSelector
              nodeId={blockId}
              value={data.credentialId}
              onChange={updateCredentialId}
              requiredScopes={MICROSOFT_MAIL_REQUIRED_SCOPES}
              editable={data.editable}
            />
          )}
        </div>
        {isNango ? (
          <p className="text-xs text-muted-foreground">
            This Gmail account reads only in runs that belong to its owner. Runs
            started by an API key or a webhook are unsupported. Folder, sender,
            and subject must be literal. Reads return at most 100 messages.
          </p>
        ) : null}
      </div>

      <Separator />

      <Accordion type="multiple" defaultValue={["data", "filters"]}>
        <AccordionItem value="data" className="border-b-0">
          <AccordionTrigger className="py-2">Data</AccordionTrigger>
          <AccordionContent className="pl-6 pr-1 pt-4">
            <EmailInboxDataFields
              blockId={blockId}
              data={data}
              update={update}
            />
          </AccordionContent>
        </AccordionItem>

        <AccordionItem value="filters" className="border-b-0">
          <AccordionTrigger className="py-2">Optional Filters</AccordionTrigger>
          <AccordionContent className="pl-6 pr-1 pt-4">
            <EmailInboxFilterFields
              blockId={blockId}
              data={data}
              update={update}
            />
          </AccordionContent>
        </AccordionItem>

        <AccordionItem value="advanced" className="border-b-0">
          <AccordionTrigger className="py-2">
            Advanced Settings
          </AccordionTrigger>
          <AccordionContent className="pl-6 pr-1 pt-4">
            <ParametersMultiSelect
              availableOutputParameters={outputParameterKeys}
              parameters={data.parameterKeys}
              onParametersChange={(parameterKeys) => update({ parameterKeys })}
            />
          </AccordionContent>
        </AccordionItem>
      </Accordion>
    </div>
  );
}

export { EmailInboxDataFields, EmailInboxEditor, EmailInboxFilterFields };
