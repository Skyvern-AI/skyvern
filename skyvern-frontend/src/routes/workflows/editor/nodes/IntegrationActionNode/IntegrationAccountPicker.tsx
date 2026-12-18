import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import {
  CustomSelectItem,
  Select,
  SelectContent,
  SelectItem,
  SelectItemText,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useGoogleConnectInPlace } from "@/hooks/useGoogleConnectInPlace";
import { useOAuthCredentialAutoFill } from "@/routes/workflows/editor/hooks/useOAuthCredentialAutoFill";
import { useMicrosoftConnectInPlace } from "@/hooks/useMicrosoftConnectInPlace";
import {
  getGoogleOAuthCredentialScopesGranted,
  hasGoogleOAuthCredentialScopes,
  isGoogleOAuthCredentialActive,
  oauthAccountLabel,
  useGoogleOAuthCredentials,
} from "@/hooks/useGoogleOAuthCredentials";
import { useIntegrationAppNames } from "@/hooks/useIntegrationCatalogQuery";
import {
  isConnectionProvider,
  isOAuthConnectionActive,
  oauthConnectionLabel,
  useOAuthConnections,
} from "@/hooks/useOAuthConnections";
import {
  getMicrosoftOAuthCredentialScopesGranted,
  getMicrosoftOAuthCredentialScopesRequested,
  isMicrosoftOAuthCredentialActive,
  normalizeMicrosoftScopeSegment,
  useMicrosoftOAuthCredentials,
} from "@/hooks/useMicrosoftOAuthCredentials";
import {
  type ConnectedGmailFlow,
  useHasCapability,
  usePageSlots,
} from "@/store/PageSlots";
import { useWorkflowSnapshotStore } from "@/store/WorkflowSnapshotStore";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import {
  isEditorMutationLocked,
  selectEditorMutationLocked,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import {
  GOOGLE_GMAIL_REQUIRED_SCOPES,
  isNarrowDriveGrant,
} from "@/util/googleScopes";
import { MICROSOFT_POWERBI_REQUIRED_SCOPES } from "@/util/microsoftScopes";
import { cn } from "@/util/utils";
import { stripBidiIsolates } from "@/util/bidiText";
import { ExclamationTriangleIcon } from "@radix-ui/react-icons";
import { useEffect, useRef, useState } from "react";
import { useRequiredFieldAria } from "../RequiredField";
import { rememberAccounts } from "./knownAccounts";
import {
  type AccountFit,
  type IntegrationCatalogEntryWithActions,
} from "./types";

export type PickerAccount = {
  id: string;
  label: string;
  active: boolean;
  fit: AccountFit;
  providerHint?: string;
  accountRecorded?: boolean;
  organizeUnavailable?: boolean;
};

const CONNECT_OPTION = "__connect__";
const ORGANIZE_ACTIONS = [
  "label_email",
  "archive_email",
  "move_email",
  "mark_email_read",
];
const GMAIL_ORGANIZE_ACTIONS = new Set(
  ORGANIZE_ACTIONS.map((id) => `gmail.${id}`),
);
const OUTLOOK_ORGANIZE_ACTIONS = new Set(
  ORGANIZE_ACTIONS.map((id) => `outlook.${id}`),
);
const RECONNECT_PREFIX = "__reconnect__:";

// Google/Microsoft fit comes from the server's account_fit; shared-route providers have one fixed scope set.
function useOAuthAccounts(
  provider: IntegrationCatalogEntryWithActions["oauthProvider"],
  actionKey: string,
  updatesEnabled: boolean,
  triggerForm: boolean,
): {
  accounts: PickerAccount[];
  isLoading: boolean;
  isFetching: boolean;
  isError: boolean;
} {
  const google = useGoogleOAuthCredentials({
    enabled: provider === "google",
    includeEmail: true,
  });
  const microsoft = useMicrosoftOAuthCredentials({
    enabled: provider === "microsoft",
    includeEmail: true,
    outlookSendOnly: updatesEnabled && actionKey === "outlook.send_email",
    outlookOrganizeOnly: OUTLOOK_ORGANIZE_ACTIONS.has(actionKey),
  });
  const connections = useOAuthConnections(
    provider,
    isConnectionProvider(provider),
  );
  const appNames = useIntegrationAppNames();
  if (isConnectionProvider(provider)) {
    return {
      isLoading: connections.isLoading,
      isFetching: connections.isFetching,
      isError: Boolean(connections.error),
      // An admin's list includes colleagues' personal accounts, which a run refuses; offer only usable ones.
      accounts: connections.connections
        .filter(
          (connection) =>
            connection.shared_with_organization || connection.connected_by_you,
        )
        .map((connection) => ({
          id: connection.id,
          label: oauthConnectionLabel(connection),
          active: isOAuthConnectionActive(connection),
          fit: "yes",
        })),
    };
  }
  if (provider === "google") {
    return {
      isLoading: google.isLoading,
      isFetching: google.isFetching,
      isError: Boolean(google.error),
      accounts: google.credentials.map((credential) => {
        const unavailable =
          GMAIL_ORGANIZE_ACTIONS.has(actionKey) &&
          credential.gmail_organize_available !== true;
        return {
          id: credential.id,
          label: oauthAccountLabel(credential, appNames),
          active: isGoogleOAuthCredentialActive(credential),
          fit:
            unavailable ||
            (triggerForm &&
              credential.action_fit?.[actionKey] !== "yes" &&
              !hasGoogleOAuthCredentialScopes(
                credential,
                GOOGLE_GMAIL_REQUIRED_SCOPES,
              ))
              ? "no"
              : (credential.action_fit?.[actionKey] ?? "unknown"),
          accountRecorded: credential.account_recorded,
          organizeUnavailable: unavailable,
          providerHint: unavailable
            ? "Gmail organization is unavailable for Google accounts."
            : updatesEnabled &&
                actionKey.startsWith("google_drive.") &&
                isNarrowDriveGrant(
                  getGoogleOAuthCredentialScopesGranted(credential),
                )
              ? "Can only see files you choose"
              : undefined,
        };
      }),
    };
  }
  return {
    isLoading: microsoft.isLoading,
    isFetching: microsoft.isFetching,
    isError: Boolean(microsoft.error),
    accounts: microsoft.credentials
      .filter(
        (credential) =>
          !updatesEnabled ||
          !actionKey.startsWith("outlook.") ||
          ![
            ...getMicrosoftOAuthCredentialScopesRequested(credential),
            ...getMicrosoftOAuthCredentialScopesGranted(credential),
          ].some(
            (scope) =>
              normalizeMicrosoftScopeSegment(scope) ===
              MICROSOFT_POWERBI_REQUIRED_SCOPES[0],
          ),
      )
      .map((credential) => ({
        id: credential.id,
        label: oauthAccountLabel(credential, appNames),
        active: isMicrosoftOAuthCredentialActive(credential),
        fit: updatesEnabled
          ? (credential.action_fit?.[actionKey] ?? "unknown")
          : "unknown",
      })),
  };
}

function accountHint(account: PickerAccount, actionKey: string): string | null {
  if (!account.active) return "Needs reconnect";
  if (account.fit === "no") {
    if (account.providerHint) return account.providerHint;
    if (GMAIL_ORGANIZE_ACTIONS.has(actionKey)) {
      return "Reconnect this Gmail account and allow email organization on Integrations.";
    }
    return "Missing permission for this action. Reconnect it on Integrations.";
  }
  if (account.fit === "unknown" && !account.providerHint)
    return "Permissions unknown";
  return null;
}

type Props = {
  nodeId: string;
  entry: IntegrationCatalogEntryWithActions;
  // "<integration id>.<action id>", the key of the server's per-account action fit.
  actionKey: string;
  value: string;
  onChange: (connectionId: string) => void;
  disabled?: boolean;
};

function ConnectionIdField({
  nodeId,
  entry,
  value,
  onChange,
  disabled,
}: Props) {
  const requiredAria = useRequiredFieldAria();
  return (
    <div className="space-y-1">
      <WorkflowBlockInputTextarea
        {...requiredAria}
        nodeId={nodeId}
        name="connectionId"
        value={value}
        onChange={onChange}
        placeholder="Connection ID"
        className="nopan text-xs"
        disabled={disabled}
        aria-label={`${entry.name} account`}
      />
      <p className="text-xs text-muted-foreground">Permissions unknown</p>
    </div>
  );
}

function OAuthAccountPicker({
  nodeId,
  entry,
  actionKey,
  value,
  onChange,
  disabled,
  additionalAccounts = [],
  additionalLoading = false,
  additionalError = false,
  brokerAccountIds = [],
  missingSavedHint,
  triggerForm = false,
}: Props & {
  additionalAccounts?: PickerAccount[];
  additionalLoading?: boolean;
  additionalError?: boolean;
  // Every loaded broker account, including ones this action cannot use and so does not list.
  brokerAccountIds?: readonly string[];
  missingSavedHint?: string;
  triggerForm?: boolean;
}) {
  const requiredAria = useRequiredFieldAria();
  const updatesEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true ||
    OUTLOOK_ORGANIZE_ACTIONS.has(actionKey);
  const canAuthorize = useHasCapability("google_oauth.authorize");
  const canAuthorizeMicrosoft = useHasCapability("microsoft_oauth.authorize");
  const activeOrgId = useActiveOrgId();
  const mutationLocked = useWorkflowYamlEditorStore(selectEditorMutationLocked);
  const [confirmAccount, setConfirmAccount] = useState<string | null>(null);
  const [needsNewAccount, setNeedsNewAccount] = useState<Set<string>>(
    new Set(),
  );
  const [pendingAccount, setPendingAccount] = useState<{
    id: string;
    value: string;
    orgId: typeof activeOrgId;
    nodeId: string;
  } | null>(null);
  const valueAtConnect = useRef(value);
  const orgAtConnect = useRef(activeOrgId);
  const nodeAtConnect = useRef(nodeId);
  const onConnected = (id: string) => {
    if (
      disabled ||
      !updatesEnabled ||
      value !== valueAtConnect.current ||
      activeOrgId !== orgAtConnect.current ||
      nodeId !== nodeAtConnect.current
    )
      return;
    if (id !== value)
      setPendingAccount({
        id,
        value: valueAtConnect.current,
        orgId: orgAtConnect.current,
        nodeId: nodeAtConnect.current,
      });
  };
  const googleConnect = useGoogleConnectInPlace(onConnected);
  const microsoftConnect = useMicrosoftConnectInPlace(onConnected, (id) => {
    if (
      activeOrgId !== orgAtConnect.current ||
      nodeId !== nodeAtConnect.current
    )
      return;
    setNeedsNewAccount((previous) => new Set(previous).add(id));
  });
  useEffect(() => setNeedsNewAccount(new Set()), [activeOrgId]);
  useEffect(() => {
    if (!pendingAccount) return;
    if (
      disabled ||
      !updatesEnabled ||
      value !== pendingAccount.value ||
      activeOrgId !== pendingAccount.orgId ||
      nodeId !== pendingAccount.nodeId
    ) {
      setPendingAccount(null);
      return;
    }
    if (!triggerForm && (mutationLocked || isEditorMutationLocked())) return;
    setPendingAccount(null);
    if (!triggerForm) useWorkflowSnapshotStore.getState().markUserEdit();
    onChange(pendingAccount.id);
    if (!triggerForm) useWorkflowHasChangesStore.getState().setHasChanges(true);
  }, [
    pendingAccount,
    mutationLocked,
    triggerForm,
    disabled,
    updatesEnabled,
    value,
    activeOrgId,
    nodeId,
    onChange,
  ]);
  const oauth = useOAuthAccounts(
    entry.oauthProvider,
    actionKey,
    updatesEnabled,
    triggerForm,
  );
  const accounts = [...oauth.accounts, ...additionalAccounts];
  const firstUsableId = accounts.find(
    (account) => account.active && account.fit !== "no",
  )?.id;
  useEffect(() => {
    rememberAccounts(
      oauth.accounts.map((account) => account.id),
      "native",
    );
    rememberAccounts(brokerAccountIds, "nango");
  });
  useOAuthCredentialAutoFill({
    nodeId,
    field: "credentialId:google",
    value,
    firstValidId: firstUsableId,
    needsAutoFill:
      triggerForm &&
      updatesEnabled &&
      !disabled &&
      !oauth.isError &&
      !additionalError,
    isLoading: oauth.isLoading || additionalLoading,
    isFetching: oauth.isFetching || additionalLoading,
    onChange,
  });
  if (oauth.isLoading || (!updatesEnabled && additionalLoading))
    return <Skeleton className="h-9 w-full" />;
  const saved = accounts.find((account) => account.id === value);
  const savedHint = saved ? accountHint(saved, actionKey) : null;
  const actionName = entry.actions
    ?.find((item) => `${entry.id}.${item.id}` === actionKey)
    ?.name.toLowerCase();
  const problem = (account: PickerAccount) =>
    account.organizeUnavailable
      ? "Gmail organization is unavailable for Google accounts."
      : needsNewAccount.has(account.id)
        ? "Account identity unavailable"
        : !account.active
          ? "Needs reconnect"
          : account.fit === "no"
            ? actionName
              ? `Missing permission to ${actionName}`
              : "Missing permission for this action"
            : null;
  const currentProblem =
    saved && (problem(saved) ?? accountHint(saved, actionKey));
  const connect = (credentialId?: string, setAccount = false) => {
    if (entry.oauthProvider === "microsoft" && entry.id === "outlook") {
      setPendingAccount(null);
      valueAtConnect.current = value;
      orgAtConnect.current = activeOrgId;
      nodeAtConnect.current = nodeId;
      void microsoftConnect.connect(
        credentialId,
        actionKey === "outlook.send_email"
          ? "outlook_mail_send"
          : OUTLOOK_ORGANIZE_ACTIONS.has(actionKey)
            ? "outlook_mail_organize"
            : "outlook_mail",
      );
      return;
    }
    if (entry.oauthProvider !== "google") {
      const page =
        entry.oauthProvider === "microsoft"
          ? "/integrations"
          : `/integrations/${encodeURIComponent(entry.id)}`;
      window.open(page, "_blank", "noopener,noreferrer");
      return;
    }
    const account = accounts.find((item) => item.id === credentialId);
    if (account?.accountRecorded === false && !setAccount) {
      setConfirmAccount(account.id);
      return;
    }
    setPendingAccount(null);
    valueAtConnect.current = value;
    orgAtConnect.current = activeOrgId;
    nodeAtConnect.current = nodeId;
    void googleConnect.connect({
      integrationId: entry.id,
      scopeProfile:
        entry.id === "google_drive"
          ? "google_drive"
          : entry.id === "gmail"
            ? GMAIL_ORGANIZE_ACTIONS.has(actionKey)
              ? "gmail_organize"
              : actionKey.includes("send")
                ? "gmail_send"
                : "gmail"
            : "google_sheets",
      credentialId,
      setAccount,
    });
  };
  return (
    <div className="ph-no-capture space-y-2" data-private>
      {oauth.isError || additionalError ? (
        <p className="text-xs text-amber-600 dark:text-amber-300">
          Could not load {entry.name} accounts.
        </p>
      ) : value &&
        !saved &&
        !(updatesEnabled && (oauth.isFetching || additionalLoading)) ? (
        <p className="text-xs text-amber-600 dark:text-amber-300">
          {missingSavedHint ??
            "Saved account is no longer connected. Pick another below."}
        </p>
      ) : savedHint && !updatesEnabled ? (
        <p className="text-xs text-amber-600 dark:text-amber-300">
          {savedHint}
        </p>
      ) : null}
      <Select
        value={value}
        disabled={disabled}
        onValueChange={(selected) => {
          if (selected === CONNECT_OPTION) {
            if (updatesEnabled) connect();
            else window.open("/integrations", "_blank", "noopener,noreferrer");
            return;
          }
          if (updatesEnabled && selected.startsWith(RECONNECT_PREFIX)) {
            const accountId = selected.slice(RECONNECT_PREFIX.length);
            connect(needsNewAccount.has(accountId) ? undefined : accountId);
            return;
          }
          onChange(selected);
        }}
      >
        <SelectTrigger
          {...requiredAria}
          className={cn(
            "nopan text-xs",
            updatesEnabled && currentProblem && "border-warning",
            updatesEnabled &&
              !value &&
              !accounts.length &&
              !additionalLoading &&
              !oauth.isError &&
              !additionalError &&
              "border-destructive",
          )}
          aria-label={`${entry.name} account${updatesEnabled && currentProblem ? `: ${currentProblem}` : updatesEnabled && !value && !accounts.length && !additionalLoading && !oauth.isError && !additionalError ? `: No ${entry.name} account connected` : ""}`}
        >
          <SelectValue
            placeholder={
              updatesEnabled &&
              !accounts.length &&
              !additionalLoading &&
              !oauth.isError &&
              !additionalError ? (
                <span className="flex items-center gap-1.5">
                  <ExclamationTriangleIcon className="size-3.5 text-destructive" />
                  No {entry.name} account connected
                </span>
              ) : (
                `Select a ${entry.name} account`
              )
            }
          >
            {updatesEnabled && saved ? (
              <span className="flex min-w-0 items-center gap-1.5">
                {currentProblem ? (
                  <span
                    role="img"
                    aria-label={currentProblem}
                    title={currentProblem}
                  >
                    <ExclamationTriangleIcon className="size-3.5 text-warning" />
                  </span>
                ) : null}
                <span className="truncate">{saved.label}</span>
              </span>
            ) : undefined}
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          {accounts.map((account) => {
            const hint = accountHint(account, actionKey);
            const accountProblem = problem(account);
            const detail = updatesEnabled
              ? (accountProblem ?? hint ?? account.providerHint)
              : (hint ?? account.providerHint);
            if (
              updatesEnabled &&
              accountProblem &&
              !brokerAccountIds.includes(account.id)
            ) {
              return (
                <CustomSelectItem
                  key={account.id}
                  value={`${RECONNECT_PREFIX}${account.id}`}
                  disabled={
                    account.organizeUnavailable ||
                    (entry.oauthProvider === "google"
                      ? !canAuthorize
                      : entry.id === "outlook" && !canAuthorizeMicrosoft)
                  }
                  textValue={account.label}
                >
                  <div className="flex w-full items-start gap-2">
                    <ExclamationTriangleIcon className="mt-0.5 size-3.5 shrink-0 text-warning" />
                    <div className="min-w-0 flex-1">
                      <SelectItemText>{account.label}</SelectItemText>
                      <p className="text-xs text-muted-foreground">
                        {accountProblem}
                      </p>
                      {account.providerHint ? (
                        <p className="text-xs text-muted-foreground">
                          {account.providerHint}
                        </p>
                      ) : null}
                    </div>
                    <span className="text-xs underline">
                      {needsNewAccount.has(account.id)
                        ? "Connect a new account"
                        : entry.oauthProvider === "google" ||
                            entry.id === "outlook"
                          ? "Reconnect"
                          : "Reconnect on Integrations"}
                    </span>
                  </div>
                </CustomSelectItem>
              );
            }
            return (
              <CustomSelectItem
                key={account.id}
                value={account.id}
                disabled={!account.active || account.fit === "no"}
                textValue={
                  updatesEnabled ? stripBidiIsolates(account.label) : undefined
                }
              >
                <div className="space-y-0.5">
                  <p className="text-sm font-medium">
                    <SelectItemText>{account.label}</SelectItemText>
                  </p>
                  {detail ? (
                    <p className="text-xs text-muted-foreground">{detail}</p>
                  ) : null}
                </div>
              </CustomSelectItem>
            );
          })}
          <SelectItem
            value={CONNECT_OPTION}
            disabled={
              updatesEnabled &&
              (entry.oauthProvider === "google"
                ? !canAuthorize
                : entry.id === "outlook" && !canAuthorizeMicrosoft)
            }
          >
            {updatesEnabled
              ? `Connect ${entry.name === "Outlook" ? "an" : "a"} ${entry.name} account`
              : "Connect another account"}
          </SelectItem>
        </SelectContent>
      </Select>
      <ConfirmDialog
        open={confirmAccount !== null}
        onOpenChange={(open) => {
          if (!open) setConfirmAccount(null);
        }}
        title="Set Google account?"
        description="This connection has no recorded Google account. Sign in with the account it should use. Workflows using this connection will use that account."
        reversible
        confirmLabel="Continue"
        confirmVariant="default"
        onConfirm={() => {
          if (confirmAccount) connect(confirmAccount, true);
          setConfirmAccount(null);
        }}
      />
    </div>
  );
}

function connectedDriveAction(
  entry: IntegrationCatalogEntryWithActions,
  actionKey: string,
) {
  if (entry.id !== "google_drive") return;
  const prefix = `${entry.id}.`;
  if (!actionKey.startsWith(prefix)) return;
  return entry.actions?.find(
    (item) => item.id === actionKey.slice(prefix.length),
  );
}

function connectedDriveAccounts(flow: ConnectedGmailFlow): PickerAccount[] {
  return flow.connections.map((connection) => ({
    id: connection.connection_id,
    label: connection.email_address
      ? `${connection.name} (${connection.email_address})`
      : connection.name,
    active: true,
    fit: "unknown",
    providerHint: "Connected account",
  }));
}

function IntegrationAccountPicker(props: Props) {
  const { connectedGoogleDriveFlow: ConnectedDriveFlow } = usePageSlots();
  if (props.entry.oauthProvider) {
    const driveAction = connectedDriveAction(props.entry, props.actionKey);
    if (ConnectedDriveFlow && driveAction) {
      return (
        <ConnectedDriveFlow>
          {(flow) => {
            const supportsConnected =
              driveAction.credentialBackends?.includes("nango") === true;
            const brokerAccountIds = flow.connections.map(
              (connection) => connection.connection_id,
            );
            return (
              <OAuthAccountPicker
                {...props}
                additionalAccounts={
                  supportsConnected ? connectedDriveAccounts(flow) : []
                }
                additionalLoading={
                  supportsConnected && flow.status === "loading"
                }
                additionalError={supportsConnected && Boolean(flow.failure)}
                brokerAccountIds={brokerAccountIds}
                missingSavedHint={
                  !supportsConnected && brokerAccountIds.includes(props.value)
                    ? `Connected Drive accounts do not support ${driveAction.name}. Pick a native account below.`
                    : undefined
                }
              />
            );
          }}
        </ConnectedDriveFlow>
      );
    }
    return <OAuthAccountPicker {...props} />;
  }
  return <ConnectionIdField {...props} />;
}

const GMAIL_TRIGGER_ENTRY: IntegrationCatalogEntryWithActions = {
  id: "gmail",
  name: "Gmail",
  status: "live",
  oauthProvider: "google",
  actions: [
    { id: "read_inbox", name: "Read inbox", description: "", inputs: {} },
  ],
};

export { IntegrationAccountPicker, OAuthAccountPicker, GMAIL_TRIGGER_ENTRY };
