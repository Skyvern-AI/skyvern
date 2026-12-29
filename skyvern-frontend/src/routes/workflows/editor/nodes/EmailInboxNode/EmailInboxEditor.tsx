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
import { GmailAccountSelector } from "@/routes/workflows/components/AccountSelectors";
import { GmailLabelCombobox } from "@/routes/workflows/components/GmailLabelCombobox";
import { refusedAsMoveSource } from "@/routes/workflows/components/gmailLabelRules";
import { MICROSOFT_MAIL_ORGANIZE_SCOPES } from "@/util/microsoftScopes";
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
  clearedInboxFilters,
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

const pad = (value: number) => String(value).padStart(2, "0");

// The native picker works in local time; the saved value carries the browser's offset for that date.
function pickerToIso(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const offset = -date.getTimezoneOffset();
  const sign = offset >= 0 ? "+" : "-";
  const minutes = Math.abs(offset);
  return `${value.slice(0, 16)}:00${sign}${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`;
}

function isoToPicker(value: string): string {
  const text = value.trim();
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(text)) return "";
  // The server reads a time with no offset as UTC; JavaScript would read it as local time.
  const date = new Date(
    /([zZ]|[+-]\d{2}:?\d{2})$/.test(text) ? text : `${text}Z`,
  );
  if (Number.isNaN(date.getTime())) return "";
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function parsePositiveInteger(value: string, fallback: number): number {
  const parsed = Number.parseInt(value, 10);
  return Number.isNaN(parsed) ? fallback : parsed;
}

function FieldLabel({
  field,
  label,
}: {
  field: keyof (typeof helpTooltips)["email_inbox"];
  label: string;
}) {
  return (
    <div className="flex gap-2">
      <Label className="text-xs text-tertiary-foreground">{label}</Label>
      <HelpTooltip content={helpTooltips["email_inbox"][field]} />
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
  const folderLabel = data.emailClient === "outlook" ? "Folder" : "Label";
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
                  ? {
                      sender: "",
                      subject: "",
                      newerThanDays: null,
                      ...clearedInboxFilters(data),
                    }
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
            onChange={(value) =>
              update({
                messageId: value,
                ...(value.trim() ? clearedInboxFilters(data) : {}),
              })
            }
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
          <FieldLabel field="folder" label={folderLabel} />
          {isNango || data.emailClient === "outlook" ? (
            <WorkflowBlockInputTextarea
              name="folder"
              nodeId={blockId}
              onChange={(next) => update({ folder: next })}
              value={data.folder}
              placeholder="Inbox"
              className="nopan text-xs"
            />
          ) : (
            <GmailLabelCombobox
              name="folder"
              ariaLabel={folderLabel}
              nodeId={blockId}
              credentialId={data.credentialId}
              value={data.folder}
              placeholder="Inbox"
              allowTemplate={!data.organizeAction}
              isHidden={
                data.organizeAction === "move" ? refusedAsMoveSource : undefined
              }
              onChange={(next) => update({ folder: next })}
            />
          )}
        </div>
      )}

      <div className="space-y-2">
        <FieldLabel
          field="prompt"
          label="Keep only emails that match (AI check)"
        />
        <WorkflowBlockInputTextarea
          name="prompt"
          nodeId={blockId}
          onChange={(next) => update({ prompt: next })}
          value={data.prompt}
          placeholder="Emails with an invoice that is due this month"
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
  const filtersApply =
    searches && !data.messageId.trim() && data.credentialSource !== "nango";
  const category = data.emailClient === "outlook" ? "category" : "label";
  return (
    <div className="space-y-3">
      {searches ? (
        <>
          <div className="space-y-2">
            <FieldLabel field="sender" label="From" />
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
            <FieldLabel field="subject" label="Subject contains" />
            <WorkflowBlockInputTextarea
              name="subject"
              nodeId={blockId}
              onChange={(next) => update({ subject: next })}
              value={data.subject}
              placeholder="Invoice"
              className="nopan text-xs"
            />
          </div>

          <div className="space-y-2">
            <FieldLabel
              field="newerThanDays"
              label="Received in the last (days)"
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

      {filtersApply ? (
        <>
          <div className="flex items-center justify-between">
            <FieldLabel field="unreadOnly" label="Unread only" />
            <Switch
              aria-label="Unread only"
              checked={data.unreadOnly}
              onCheckedChange={(checked) => update({ unreadOnly: checked })}
            />
          </div>

          <div className="space-y-2">
            <FieldLabel
              field="skipLabel"
              label={`Skip emails with this ${category}`}
            />
            {data.emailClient === "gmail" ? (
              <GmailLabelCombobox
                name="skipLabel"
                ariaLabel="Skip emails with this label"
                nodeId={blockId}
                credentialId={data.credentialId}
                value={data.skipLabel}
                placeholder="done"
                allowTemplate={!data.organizeAction}
                onChange={(next) => update({ skipLabel: next })}
              />
            ) : (
              <WorkflowBlockInputTextarea
                name="skipLabel"
                nodeId={blockId}
                onChange={(next) => update({ skipLabel: next })}
                value={data.skipLabel}
                placeholder="Done"
                className="nopan text-xs"
              />
            )}
          </div>

          <div className="flex items-center justify-between gap-2">
            <FieldLabel
              field="receivedSinceRunStart"
              label="Only emails received after this run started"
            />
            <Switch
              aria-label="Only emails received after this run started"
              checked={data.receivedSinceRunStart}
              onCheckedChange={(checked) =>
                update({ receivedSinceRunStart: checked })
              }
            />
          </div>

          <div className="space-y-2">
            <FieldLabel field="receivedAfter" label="Received after" />
            <WorkflowBlockInputTextarea
              name="receivedAfter"
              nodeId={blockId}
              onChange={(next) => update({ receivedAfter: next })}
              value={data.receivedAfter}
              placeholder="2026-12-07T09:00:00-08:00"
              className="nopan text-xs"
            />
            <Input
              type="datetime-local"
              aria-label="Pick received after"
              value={isoToPicker(data.receivedAfter)}
              onChange={(event) =>
                update({
                  receivedAfter: event.currentTarget.value
                    ? pickerToIso(event.currentTarget.value)
                    : "",
                })
              }
              className="nopan text-xs [color-scheme:light] dark:[color-scheme:dark]"
            />
          </div>

          <div className="space-y-2">
            <FieldLabel field="maxWaitSeconds" label="Wait up to (seconds)" />
            <Input
              type="number"
              min={1}
              max={1800}
              value={data.maxWaitSeconds ?? ""}
              onChange={(event) => {
                const maxWaitSeconds = parseNullablePositiveInteger(
                  event.currentTarget.value,
                );
                update({
                  maxWaitSeconds,
                  // A wait adds no time bound, so without one it would return mail that was already there. Only a
                  // newly set wait turns run start on, so switching it off later sticks.
                  ...(maxWaitSeconds != null &&
                    data.maxWaitSeconds == null &&
                    !data.receivedAfter.trim() &&
                    !data.receivedSinceRunStart && {
                      receivedSinceRunStart: true,
                    }),
                });
              }}
              placeholder="No wait"
              className="nopan text-xs"
            />
          </div>
        </>
      ) : null}

      {data.organizeAction &&
      data.emailClient === "gmail" &&
      data.credentialSource !== "nango" ? (
        <div className="flex items-center justify-between gap-2">
          <FieldLabel
            field="skipKnownSenders"
            label="Leave people you know alone"
          />
          <Switch
            aria-label="Leave people you know alone"
            checked={data.skipKnownSenders}
            onCheckedChange={(checked) => update({ skipKnownSenders: checked })}
          />
        </div>
      ) : null}

      <div className="space-y-2">
        <FieldLabel field="maxResults" label="Most emails to read" />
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
            <FieldLabel field="includeBody" label="Include the email text" />
            <Switch
              checked={data.includeBody}
              onCheckedChange={(checked) => update({ includeBody: checked })}
            />
          </div>

          <div className="flex items-center justify-between">
            <FieldLabel
              field="downloadAttachments"
              label="Save attachments as files"
            />
            <Switch
              aria-label="Save attachments as files"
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
      ...(data.organizeAction && { organizeAction: null, organizeLabel: null }),
      ...(emailClient === "outlook" && {
        skipSenders: [],
        skipKnownSenders: false,
        checkedLabel: null,
      }),
      ...leaveNativeGmail,
      loadedSettings: undefined,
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
          <FieldLabel field="emailClient" label="Inbox" />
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
          />
          {data.emailClient === "gmail" ? (
            <GmailAccountSelector
              purpose={data.organizeAction ? "organize" : "read"}
              nodeId={blockId}
              credentialId={data.credentialId}
              credentialSource={data.credentialSource ?? "native"}
              disabled={!editable || readOnly}
              onChange={(id) =>
                updateCredentialId(id, {
                  ...(data.credentialSource === "nango" || data.connectionId
                    ? { credentialSource: "native", connectionId: "" }
                    : {}),
                  ...(id !== data.credentialId ? clearMessageId : {}),
                })
              }
            />
          ) : (
            <MicrosoftOAuthCredentialSelector
              nodeId={blockId}
              value={data.credentialId}
              onChange={updateCredentialId}
              requiredScopes={
                data.organizeAction
                  ? MICROSOFT_MAIL_ORGANIZE_SCOPES
                  : MICROSOFT_MAIL_REQUIRED_SCOPES
              }
              editable={data.editable}
            />
          )}
        </div>
        {data.emailClient === "outlook" ? (
          <>
            <div className="space-y-2">
              <Label className="text-xs text-tertiary-foreground">Action</Label>
              <Select
                value={data.organizeAction ?? "read"}
                disabled={!editable || readOnly}
                onValueChange={(value) =>
                  update({
                    organizeAction:
                      value === "read"
                        ? null
                        : (value as EmailInboxNodeData["organizeAction"]),
                    organizeLabel: null,
                  })
                }
              >
                <SelectTrigger className="nopan text-xs" aria-label="Action">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="read">Read inbox</SelectItem>
                  <SelectItem value="label">Categorize email</SelectItem>
                  <SelectItem value="archive">Archive email</SelectItem>
                  <SelectItem value="move">Move email</SelectItem>
                  <SelectItem value="mark_read">Mark email read</SelectItem>
                </SelectContent>
              </Select>
            </div>
            {data.organizeAction === "label" ||
            data.organizeAction === "move" ? (
              <div className="space-y-2">
                <Label
                  htmlFor={`${blockId}-target`}
                  className="text-xs text-tertiary-foreground"
                >
                  {data.organizeAction === "label"
                    ? "Category"
                    : "Destination folder"}
                </Label>
                <Input
                  id={`${blockId}-target`}
                  value={data.organizeLabel ?? ""}
                  disabled={!editable || readOnly}
                  onChange={(event) =>
                    update({ organizeLabel: event.target.value })
                  }
                />
              </div>
            ) : null}
          </>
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
