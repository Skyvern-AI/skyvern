import { PlusIcon } from "@radix-ui/react-icons";
import { useNodesData } from "@xyflow/react";
import { useContext } from "react";

import { HelpTooltip } from "@/components/HelpTooltip";
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion";
import { Label } from "@/components/ui/label";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { WorkflowBlockInput } from "@/components/WorkflowBlockInput";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { Badge } from "@/components/ui/badge";
import CloudContext from "@/store/CloudContext";

import { CredentialSourceSelector } from "@/routes/workflows/components/CredentialSourceSelector";
import { type EmailTransport } from "@/routes/workflows/types/workflowTypes";

import {
  AI_IMPROVE_CONFIGS,
  CLOUD_PLATFORM_EMAIL_SENDER,
  EMAIL_BLOCK_SENDER,
  SKYVERN_DOWNLOAD_DIRECTORY,
} from "../../constants";
import { helpTooltips } from "../../helpContent";
import { useIsFirstBlockInWorkflow } from "../../hooks/useIsFirstNodeInWorkflow";
import { splitEmailList } from "../../workflowEditorUtils";
import { EmailBodyFormatSelect } from "../components/EmailBodyFormatSelect";
import { WorkflowBlockParameterSelect } from "../WorkflowBlockParameterSelect";
import { type SendEmailNode, type SendEmailNodeData } from "./types";
import { useUpdate } from "../../useUpdate";

function SendEmailEditor({ blockId }: { blockId: string }) {
  // The sidebar mount lives outside the per-node renderer, so a useReactFlow().getNode(id)
  // snapshot does not re-render after updateNodeData commits; subscribe to the data slice instead.
  const nodeSlice = useNodesData<SendEmailNode>(blockId);
  if (!nodeSlice || nodeSlice.type !== "sendEmail") {
    return null;
  }
  return <SendEmailEditorBody blockId={blockId} data={nodeSlice.data} />;
}

function SendEmailEditorBody({
  blockId,
  data,
}: {
  blockId: string;
  data: SendEmailNodeData;
}) {
  const update = useUpdate<SendEmailNodeData>({
    id: blockId,
    editable: data.editable,
  });
  return <SendEmailFields blockId={blockId} data={data} update={update} />;
}

// Saving a workflow that sends only through Gmail removes these parameters, and
// the server declares them again for an SMTP block that does not name them.
// The Gmail trigger passes the whole email as the `email` input; `id` is its Gmail message ID.
const TRIGGER_EMAIL_ID = "{{ email.id }}";

// Microsoft lets an app upload bigger attachments only with its mail write permission, which Integrations calls
// email organization.
const connectedAttachmentsHelp = (transport: EmailTransport) =>
  `Attach the files this run downloaded, plus any files or folders from this run, uploaded files or file URLs under Other files, up to 25 MB in all.${transport === "outlook" ? " More than 2 MB needs email organization enabled for the account on Integrations." : ""}`;

const PLATFORM_SMTP_SECRET_FIELDS = [
  ["smtpHostSecretParameterKey", "smtp_host"],
  ["smtpPortSecretParameterKey", "smtp_port"],
  ["smtpUsernameSecretParameterKey", "smtp_username"],
  ["smtpPasswordSecretParameterKey", "smtp_password"],
] as const;

type SendEmailFieldsProps = {
  blockId: string;
  data: SendEmailNodeData;
  update: (updates: Partial<SendEmailNodeData>) => unknown;
  showTransport?: boolean;
  showAccount?: boolean;
  // Replying in a thread is Gmail's; another app's send action hides it.
  showReply?: boolean;
  // The provider block's layout: what a send needs, then the optional fields, as Read inbox lays its fields out.
  sections?: boolean;
};

function SendEmailFields({
  blockId,
  data,
  update,
  showTransport = true,
  showAccount = true,
  showReply = true,
  sections = false,
}: SendEmailFieldsProps) {
  const {
    editable,
    recipients,
    subject,
    body,
    bodyFormat,
    fileAttachments,
    transport,
    credentialId,
    credentialSource,
    connectionId,
    replyToMessageId,
    cc,
    bcc,
  } = data;
  const isFirstWorkflowBlock = useIsFirstBlockInWorkflow({ id: blockId });
  const isGmail = transport === "gmail";
  const isConnectedEmail = isGmail || transport === "outlook";
  const isReply = isGmail && Boolean(replyToMessageId?.trim());
  const hasCustomReply = isReply && replyToMessageId !== TRIGGER_EMAIL_ID;

  // Each sender's settings stay in the node while the other is selected, so switching back
  // restores them; saving keeps only the selected sender's fields.
  const changeTransport = (next: EmailTransport) => {
    if (next !== "gmail") {
      update({ transport: next });
      return;
    }
    const namedPlatformSecrets = PLATFORM_SMTP_SECRET_FIELDS.filter(
      ([field, key]) => data[field] === key,
    );
    update({
      transport: next,
      ...Object.fromEntries(
        namedPlatformSecrets.map(([field]) => [field, undefined]),
      ),
    });
  };

  const replyField =
    showReply && isGmail && credentialSource !== "nango" ? (
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <Label
            htmlFor={`${blockId}-reply`}
            className="text-xs text-tertiary-foreground"
          >
            Reply to the email that started this agent
          </Label>
          <Switch
            id={`${blockId}-reply`}
            checked={isReply}
            disabled={!editable}
            onCheckedChange={(checked) =>
              update({ replyToMessageId: checked ? TRIGGER_EMAIL_ID : "" })
            }
          />
        </div>
        {hasCustomReply ? (
          <div className="space-y-2">
            <Label
              htmlFor={`${blockId}-reply-to-message-id`}
              className="text-xs text-tertiary-foreground"
            >
              Message to reply to
            </Label>
            <WorkflowBlockInput
              id={`${blockId}-reply-to-message-id`}
              name="replyToMessageId"
              nodeId={blockId}
              value={replyToMessageId}
              onChange={(value) => update({ replyToMessageId: value })}
              disabled={!editable}
              className="nopan text-xs"
            />
          </div>
        ) : null}
      </div>
    ) : null;
  const toField = (
    <div className="space-y-2">
      <div className="flex justify-between">
        <Label className="text-xs text-tertiary-foreground">
          {isConnectedEmail ? "To" : "Recipients"}
        </Label>
        {isFirstWorkflowBlock ? (
          <div className="flex justify-end text-xs text-muted-foreground">
            Tip: Use the {"+"} button to add inputs!
          </div>
        ) : null}
      </div>
      <WorkflowBlockInput
        name="recipients"
        nodeId={blockId}
        onChange={(value) => update({ recipients: value })}
        value={recipients}
        placeholder={
          isReply
            ? "Sender of the original email (leave empty)"
            : "example@gmail.com, example2@gmail.com..."
        }
        className="nopan text-xs"
      />
    </div>
  );
  const ccBccFields = isConnectedEmail ? (
    <>
      <div className="space-y-2">
        <Label className="text-xs text-tertiary-foreground">Cc</Label>
        <WorkflowBlockInput
          name="cc"
          nodeId={blockId}
          onChange={(value) => update({ cc: value })}
          value={cc}
          className="nopan text-xs"
        />
      </div>
      <div className="space-y-2">
        <Label className="text-xs text-tertiary-foreground">Bcc</Label>
        <WorkflowBlockInput
          name="bcc"
          nodeId={blockId}
          onChange={(value) => update({ bcc: value })}
          value={bcc}
          className="nopan text-xs"
        />
      </div>
    </>
  ) : null;
  const subjectField = (
    <div className="space-y-2">
      <Label className="text-xs text-tertiary-foreground">Subject</Label>
      <WorkflowBlockInput
        name="subject"
        nodeId={blockId}
        onChange={(value) => update({ subject: value })}
        value={isReply ? "" : subject}
        disabled={!editable || isReply}
        hideParameterSelect={isReply}
        placeholder={
          isReply
            ? "Re: <original subject>"
            : "Your Run is Finished {{workflow_run_id}}"
        }
        className="nopan text-xs"
      />
    </div>
  );
  const bodyField = (
    <div className="space-y-2">
      <div className="flex items-center justify-between">
        <Label className="text-xs text-tertiary-foreground">Body</Label>
        {sections ? null : (
          <EmailBodyFormatSelect
            value={bodyFormat}
            onChange={(next) => update({ bodyFormat: next })}
            disabled={!editable}
          />
        )}
      </div>
      <WorkflowBlockInputTextarea
        name="body"
        aiImprove={AI_IMPROVE_CONFIGS.sendEmail.body}
        nodeId={blockId}
        onChange={(value) => update({ body: value })}
        value={body}
        placeholder="What would you like to say?"
        className="nopan text-xs"
      />
    </div>
  );
  const attachmentEntries = splitEmailList(fileAttachments);
  const attachDownloads = attachmentEntries.includes(
    SKYVERN_DOWNLOAD_DIRECTORY,
  );
  // Only the downloads entry is dropped and the rest stays as typed: the input skips its next prop sync after a
  // keystroke, so a value that did not change with the keystroke (a trailing ", ") would hide the next "+" pick.
  const otherFiles = attachDownloads
    ? fileAttachments
        .replace(
          new RegExp(`(^|,)\\s*${SKYVERN_DOWNLOAD_DIRECTORY}\\s*(?=,|$)`, "g"),
          "",
        )
        .replace(/^\s*,\s*/, "")
    : fileAttachments;
  const updateAttachments = (attach: boolean, other: string) =>
    update({
      fileAttachments: attach
        ? [SKYVERN_DOWNLOAD_DIRECTORY, other]
            .filter((part) => part.trim())
            .join(", ")
        : other,
    });
  const attachmentsField = (
    <div className="space-y-2">
      <div className="flex gap-2">
        <Label className="text-xs text-tertiary-foreground">
          File Attachments
        </Label>
        <HelpTooltip
          content={
            isConnectedEmail
              ? connectedAttachmentsHelp(transport)
              : helpTooltips["sendEmail"]["fileAttachments"]
          }
        />
      </div>
      <div className="flex items-center justify-between gap-2">
        <Label
          htmlFor={`${blockId}-attach-downloads`}
          className="text-xs text-tertiary-foreground"
        >
          Attach files this run downloaded
        </Label>
        <Switch
          id={`${blockId}-attach-downloads`}
          checked={attachDownloads}
          disabled={!editable}
          onCheckedChange={(checked) => updateAttachments(checked, otherFiles)}
        />
      </div>
      <div className="space-y-2">
        <Label
          htmlFor={`${blockId}-other-files`}
          className="text-xs text-tertiary-foreground"
        >
          Other files
        </Label>
        <div className="flex items-start gap-1">
          <div className="min-w-0 flex-1">
            <WorkflowBlockInput
              id={`${blockId}-other-files`}
              name="fileAttachments"
              nodeId={blockId}
              value={otherFiles}
              onChange={(value) => updateAttachments(attachDownloads, value)}
              disabled={!editable}
              hideParameterSelect
              className="nopan text-xs"
            />
          </div>
          {editable ? (
            // The input's own picker appends with no separator; each file here is a comma-separated entry.
            <Popover>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  aria-label="Add a file from a value"
                  className="mt-1.5 rounded p-1 hover:bg-muted"
                >
                  <PlusIcon className="size-4" />
                </button>
              </PopoverTrigger>
              <PopoverContent className="w-fit max-w-sm">
                <WorkflowBlockParameterSelect
                  nodeId={blockId}
                  onAdd={(parameterKey) =>
                    updateAttachments(
                      attachDownloads,
                      otherFiles.trim()
                        ? `${otherFiles.replace(/[\s,]+$/, "")}, {{${parameterKey}}}`
                        : `{{${parameterKey}}}`,
                    )
                  }
                />
              </PopoverContent>
            </Popover>
          ) : null}
        </div>
      </div>
    </div>
  );

  if (sections) {
    const optionalCount = [
      cc.trim(),
      bcc.trim(),
      bodyFormat === "html",
      attachDownloads,
      otherFiles.trim(),
      isReply,
    ].filter(Boolean).length;
    return (
      <Accordion type="multiple" defaultValue={["data"]}>
        <AccordionItem value="data" className="border-b-0">
          <AccordionTrigger className="py-2">Data</AccordionTrigger>
          <AccordionContent className="space-y-4 pl-6 pr-1 pt-4">
            {toField}
            {subjectField}
            {bodyField}
          </AccordionContent>
        </AccordionItem>
        <AccordionItem value="optional" className="border-b-0">
          <AccordionTrigger className="py-2">
            <span className="flex items-center gap-2">
              Optional
              {optionalCount ? (
                <Badge variant="secondary" data-testid="send-optional-count">
                  {optionalCount}
                </Badge>
              ) : null}
            </span>
          </AccordionTrigger>
          <AccordionContent className="space-y-4 pl-6 pr-1 pt-4">
            {ccBccFields}
            <EmailBodyFormatSelect
              value={bodyFormat}
              onChange={(next) => update({ bodyFormat: next })}
              disabled={!editable}
            />
            {attachmentsField}
            {replyField}
          </AccordionContent>
        </AccordionItem>
      </Accordion>
    );
  }

  return (
    <div data-testid="send-email-block-form" className="space-y-4 px-4 py-4">
      {showTransport ? (
        <div className="space-y-2">
          <Label className="text-xs text-tertiary-foreground">Send from</Label>
          <Select
            value={transport}
            onValueChange={(next) => changeTransport(next as EmailTransport)}
            disabled={!editable}
          >
            <SelectTrigger
              aria-label="Send from"
              className="nopan text-xs"
              data-testid="send-email-transport"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="smtp">Skyvern or your SMTP server</SelectItem>
              <SelectItem value="gmail">Gmail account</SelectItem>
            </SelectContent>
          </Select>
        </div>
      ) : null}
      {showAccount && isGmail ? (
        <div className="space-y-2">
          <div className="flex gap-2">
            <Label className="text-xs text-tertiary-foreground">
              Gmail account
            </Label>
            <HelpTooltip content="The email is sent from this account. Only accounts connected for sending on the Integrations page are listed." />
          </div>
          <CredentialSourceSelector
            provider="gmail"
            purpose={data.replyToMessageId ? "reply" : "send"}
            nodeId={blockId}
            credentialId={credentialId}
            credentialSource={credentialSource ?? "native"}
            connectionId={connectionId ?? ""}
            disabled={!editable}
            onChange={(source, id) =>
              update(
                source === "native"
                  ? {
                      credentialSource: "native",
                      connectionId: "",
                      credentialId: id,
                      ...(id &&
                        credentialId &&
                        id !== credentialId && { replyToMessageId: "" }),
                    }
                  : {
                      credentialSource: "nango",
                      connectionId: id,
                      credentialId: "",
                      replyToMessageId: "",
                    },
              )
            }
          />
        </div>
      ) : null}
      {replyField}
      <Separator />
      {toField}
      {ccBccFields}
      <Separator />
      {subjectField}
      {bodyField}
      <Separator />
      {attachmentsField}
      {isConnectedEmail ? null : (
        <SmtpAdvancedSettings blockId={blockId} data={data} />
      )}
    </div>
  );
}

function SmtpAdvancedSettings({
  blockId,
  data,
}: {
  blockId: string;
  data: SendEmailNode["data"];
}) {
  const {
    editable,
    sender,
    customSmtpHost,
    customSmtpPort,
    customSmtpUsername,
    customSmtpPassword,
  } = data;
  const update = useUpdate<SendEmailNode["data"]>({ id: blockId, editable });
  const isCloud = useContext(CloudContext);
  const sendsFromPlatform = isCloud && !customSmtpHost?.trim();

  return (
    <>
      <Separator />
      {sendsFromPlatform ? (
        <p
          className="text-xs text-muted-foreground"
          data-testid="send-email-platform-sender"
        >
          Sent from {CLOUD_PLATFORM_EMAIL_SENDER}. To send from your own
          address, connect a Gmail account under Send from, or set a custom SMTP
          server in Advanced Settings.
        </p>
      ) : null}
      <Accordion type="single" collapsible>
        <AccordionItem value="advanced" className="border-b-0">
          <AccordionTrigger className="py-0">
            Advanced Settings
          </AccordionTrigger>
          <AccordionContent className="pl-6 pr-1 pt-1">
            <div className="space-y-4 pt-4">
              <div className="space-y-2">
                <div className="flex gap-2">
                  <Label className="text-xs text-tertiary-foreground">
                    Sender (From)
                  </Label>
                  <HelpTooltip
                    content={
                      isCloud
                        ? `The From address when you use a custom SMTP server below; set it to an address that server is allowed to send as. Without one, mail is sent from ${CLOUD_PLATFORM_EMAIL_SENDER} and this field is not used.`
                        : "The From address for the email. When using a custom SMTP server below, set this to an address that server is allowed to send as."
                    }
                  />
                </div>
                <WorkflowBlockInput
                  name="sender"
                  nodeId={blockId}
                  onChange={(value) => update({ sender: value })}
                  // New steps are pre-filled with the OSS default, which Cloud never sends from.
                  value={
                    sendsFromPlatform && sender === EMAIL_BLOCK_SENDER
                      ? ""
                      : sender
                  }
                  placeholder={
                    isCloud ? "you@yourdomain.com" : "hello@skyvern.com"
                  }
                  className="nopan text-xs"
                />
              </div>
              <Separator />
              <div className="space-y-1">
                <Label className="text-xs text-tertiary-foreground">
                  Custom SMTP Server (Optional)
                </Label>
                <p className="text-xs text-muted-foreground">
                  Send through your own SMTP server instead of Skyvern's default
                  sender. Leave blank to use the default. Port 465 uses implicit
                  TLS; other ports use STARTTLS.
                </p>
              </div>
              <div className="space-y-2">
                <Label className="text-xs text-tertiary-foreground">
                  SMTP Host
                </Label>
                <WorkflowBlockInput
                  name="customSmtpHost"
                  nodeId={blockId}
                  onChange={(value) => update({ customSmtpHost: value })}
                  value={customSmtpHost ?? ""}
                  placeholder="smtp.example.com"
                  className="nopan text-xs"
                />
              </div>
              <div className="space-y-2">
                <div className="flex gap-2">
                  <Label className="text-xs text-tertiary-foreground">
                    SMTP Port
                  </Label>
                  <HelpTooltip content="Numeric only. Defaults to 587 if left blank." />
                </div>
                <WorkflowBlockInput
                  name="customSmtpPort"
                  nodeId={blockId}
                  onChange={(value) =>
                    update({ customSmtpPort: value.replace(/[^0-9]/g, "") })
                  }
                  value={customSmtpPort ?? ""}
                  placeholder="587"
                  className="nopan text-xs"
                />
                {customSmtpPort &&
                  (Number(customSmtpPort) < 1 ||
                    Number(customSmtpPort) > 65535) && (
                    <p className="text-xs text-destructive">
                      Port must be between 1 and 65535.
                    </p>
                  )}
              </div>
              <div className="space-y-2">
                <Label className="text-xs text-tertiary-foreground">
                  SMTP Username
                </Label>
                <WorkflowBlockInput
                  name="customSmtpUsername"
                  nodeId={blockId}
                  onChange={(value) => update({ customSmtpUsername: value })}
                  value={customSmtpUsername ?? ""}
                  placeholder="you@example.com"
                  className="nopan text-xs"
                />
              </div>
              <div className="space-y-2">
                <div className="flex gap-2">
                  <Label className="text-xs text-tertiary-foreground">
                    SMTP Password
                  </Label>
                  <HelpTooltip content="Encrypted at rest on Skyvern Cloud and on self-hosted deployments with encryption keys configured; stored as-is otherwise. For Gmail, use an App Password. You can also reference a secret parameter." />
                </div>
                <WorkflowBlockInput
                  name="customSmtpPassword"
                  nodeId={blockId}
                  type="password"
                  onChange={(value) => update({ customSmtpPassword: value })}
                  value={customSmtpPassword ?? ""}
                  className="nopan text-xs"
                />
              </div>
            </div>
          </AccordionContent>
        </AccordionItem>
      </Accordion>
    </>
  );
}

export { SendEmailEditor, SendEmailFields };
