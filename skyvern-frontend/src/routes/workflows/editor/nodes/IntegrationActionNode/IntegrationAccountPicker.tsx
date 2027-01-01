import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import {
  CustomSelectItem,
  Select,
  SelectContent,
  SelectItem,
  SelectSeparator,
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
import { useMicrosoftReconnectPolicy } from "@/hooks/useMicrosoftReconnectPolicy";
import type {
  GoogleOAuthCredential,
  MicrosoftOAuthCredential,
} from "@/api/types";
import { SharedMailboxPermissionDialog } from "@/components/SharedMailboxPermissionDialog";
import {
  getGoogleOAuthCredentialScopesGranted,
  hasGoogleOAuthCredentialScopes,
  isColleaguesGoogleAccount,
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
  getMicrosoftOAuthCredentialScopesRequested,
  hasMicrosoftOAuthCredentialScopes,
  isMicrosoftOAuthCredentialActive,
  matchesMicrosoftOAuthIntegrationScopes,
  useMicrosoftOAuthCredentials,
} from "@/hooks/useMicrosoftOAuthCredentials";
import { useHasCapability } from "@/store/PageSlots";
import { usePickerConnection } from "@/components/google-account/usePickerConnection";
import {
  PickerIdentity,
  accountTriggerClass,
  type Identity,
} from "@/components/google-account/AccountIdentity";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import {
  GOOGLE_GMAIL_MODIFY_SCOPE,
  GOOGLE_GMAIL_REQUIRED_SCOPES,
  isNarrowDriveGrant,
} from "@/util/googleScopes";
import { cn } from "@/util/utils";
import { stripBidiIsolates } from "@/util/bidiText";
import { PlusIcon, ExclamationTriangleIcon } from "@radix-ui/react-icons";
import { useEffect, useState } from "react";
import { useWorkflowScopeReadOnly } from "../../WorkflowScopeContext";
import { useRequiredFieldAria } from "../RequiredField";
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
  account?: Identity;
  google?: GoogleOAuthCredential;
  accountRecorded?: boolean;
  organizeUnavailable?: boolean;
  // It may do what the step does, but not read the email that the step answers.
  cannotReadReply?: boolean;
  microsoft?: MicrosoftOAuthCredential;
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

const sendsGmail = (actionKey: string) =>
  actionKey.startsWith("gmail.") && actionKey.includes("send");

// Google/Microsoft fit comes from the server's account_fit, or in a trigger's form from the scopes the trigger needs;
// shared-route providers have one fixed scope set.
function useOAuthAccounts(
  {
    oauthProvider: provider,
    requiredScopes = [],
  }: IntegrationCatalogEntryWithActions,
  actionKey: string,
  updatesEnabled: boolean,
  triggerNeeds: readonly string[] | undefined,
  answers: (id: string) => boolean,
): {
  accounts: PickerAccount[];
  organizeUnavailable?: boolean;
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
    const organizeUnavailable =
      GMAIL_ORGANIZE_ACTIONS.has(actionKey) &&
      google.gmailOrganizeAvailable === false;
    return {
      organizeUnavailable,
      isLoading: google.isLoading,
      isFetching: google.isFetching,
      isError: Boolean(google.error),
      accounts: google.credentials.map((credential) => {
        // The fit also counts gmail.modify, but a run sends only with the send scope and a confirmed address.
        const fit = triggerNeeds
          ? hasGoogleOAuthCredentialScopes(credential, triggerNeeds)
            ? "yes"
            : "no"
          : sendsGmail(actionKey) && credential.gmail_send_ready === false
            ? "no"
            : (credential.action_fit?.[actionKey] ?? "unknown");
        const cannotReadReply =
          fit !== "no" &&
          answers(credential.id) &&
          !hasGoogleOAuthCredentialScopes(
            credential,
            GOOGLE_GMAIL_REQUIRED_SCOPES,
          );
        return {
          id: credential.id,
          label: oauthAccountLabel(credential, appNames),
          account: credential,
          google: credential,
          active: isGoogleOAuthCredentialActive(credential),
          fit: organizeUnavailable || cannotReadReply ? "no" : fit,
          cannotReadReply,
          accountRecorded: credential.account_recorded,
          organizeUnavailable,
          providerHint: organizeUnavailable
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
  // An account with no record of what it asked for could be any product's, so it stays in the list.
  const belongsToOtherProduct = (credential: MicrosoftOAuthCredential) =>
    getMicrosoftOAuthCredentialScopesRequested(credential).length > 0 &&
    !matchesMicrosoftOAuthIntegrationScopes(credential, requiredScopes);
  return {
    isLoading: microsoft.isLoading,
    isFetching: microsoft.isFetching,
    isError: Boolean(microsoft.error),
    accounts: microsoft.credentials
      .filter((credential) => !belongsToOtherProduct(credential))
      .map((credential) => ({
        id: credential.id,
        label: oauthAccountLabel(credential, appNames),
        active: isMicrosoftOAuthCredentialActive(credential),
        account: credential,
        fit: triggerNeeds
          ? hasMicrosoftOAuthCredentialScopes(credential, triggerNeeds)
            ? "yes"
            : "no"
          : updatesEnabled
            ? (credential.action_fit?.[actionKey] ?? "unknown")
            : "unknown",
        microsoft: credential,
      })),
  };
}

function accountHint(
  account: PickerAccount,
  actionKey: string,
  triggerForm: boolean,
): string | null {
  if (!account.active) return "Needs reconnect";
  if (account.fit === "no") {
    if (account.providerHint) return account.providerHint;
    if (GMAIL_ORGANIZE_ACTIONS.has(actionKey)) {
      return "Reconnect this Gmail account and allow email organization on Integrations.";
    }
    return `Missing permission for this ${triggerForm ? "trigger" : "action"}. Reconnect it on Integrations.`;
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
  // The email answers another one, which its account must also be able to read.
  replies?: boolean;
  // The scopes a trigger needs. Set only in a trigger's form, where a pick changes no step of the agent.
  triggerNeeds?: readonly string[];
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
  disabled: disabledByStep,
  replies = false,
  triggerNeeds,
}: Props) {
  const triggerForm = triggerNeeds !== undefined;
  const requiredAria = useRequiredFieldAria();
  const readOnly = useWorkflowScopeReadOnly();
  const disabled = disabledByStep || readOnly;
  const updatesEnabled =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true ||
    OUTLOOK_ORGANIZE_ACTIONS.has(actionKey);
  const canAuthorize = useHasCapability("google_oauth.authorize");
  const canAuthorizeMicrosoft = useHasCapability("microsoft_oauth.authorize");
  const reconnectPolicy = useMicrosoftReconnectPolicy();
  const google = entry.oauthProvider === "google";
  const inPlace = google || updatesEnabled;
  // The first account of a step keeps the email that the step answers; another account clears it.
  const answers = (id?: string) => replies && (!value || id === value);
  const oauth = useOAuthAccounts(
    entry,
    actionKey,
    updatesEnabled,
    triggerNeeds,
    answers,
  );
  const { accounts } = oauth;
  const {
    begin,
    onConnected,
    filled,
    picked,
    itemProps,
    connecting,
    activeOrgId,
    isCurrent,
  } = usePickerConnection({
    nodeId,
    value,
    onChange,
    isUsable: (id) => {
      if (!google) return true;
      if (oauth.isFetching || oauth.isError) return undefined;
      const account = accounts.find((item) => item.id === id);
      return account && account.active && account.fit !== "no";
    },
    disabled,
    provider: google ? "google" : "microsoft",
    triggerForm,
  });
  const [confirmAccount, setConfirmAccount] = useState<string | null>(null);
  const [needsNewAccount, setNeedsNewAccount] = useState<Set<string>>(
    new Set(),
  );
  const googleConnect = useGoogleConnectInPlace();
  const microsoftConnect = useMicrosoftConnectInPlace(onConnected, (id) => {
    if (!isCurrent()) return;
    setNeedsNewAccount((previous) => new Set(previous).add(id));
  });
  useEffect(() => setNeedsNewAccount(new Set()), [activeOrgId]);
  const firstUsableId = accounts.find(
    (account) => account.active && account.fit !== "no",
  )?.id;
  useOAuthCredentialAutoFill({
    nodeId,
    field: "credentialId:google",
    value,
    firstValidId: firstUsableId,
    needsAutoFill:
      triggerForm &&
      updatesEnabled &&
      !disabled &&
      !connecting &&
      !oauth.isError,
    isLoading: oauth.isLoading,
    isFetching: oauth.isFetching,
    onChange: (id) => {
      filled(id);
      onChange(id);
    },
  });
  if (oauth.isLoading)
    return <Skeleton data-account-field="loading" className="h-9 w-full" />;
  const saved = accounts.find((account) => account.id === value);
  const savedHint = saved ? accountHint(saved, actionKey, triggerForm) : null;
  const actionName = entry.actions
    ?.find((item) => `${entry.id}.${item.id}` === actionKey)
    ?.name.toLowerCase();
  const microsoftProfile =
    actionKey === "outlook.send_email"
      ? "outlook_mail_send"
      : OUTLOOK_ORGANIZE_ACTIONS.has(actionKey)
        ? "outlook_mail_organize"
        : (entry.oauthScopeProfile ?? entry.id);
  const reconnectBlocked = (account: PickerAccount) => {
    if (!account.microsoft) return null;
    const policy = reconnectPolicy(account.microsoft, microsoftProfile);
    if (policy === "not_yours")
      return "Only the person who connected this account can reconnect it.";
    if (policy === "personal_first")
      return "Make this account personal on Integrations first.";
    return null;
  };
  const problem = (account: PickerAccount) =>
    account.organizeUnavailable
      ? "Gmail organization is unavailable for Google accounts."
      : needsNewAccount.has(account.id)
        ? "Account identity unavailable"
        : !account.active
          ? "Needs reconnect"
          : account.fit === "no"
            ? actionName && !account.cannotReadReply
              ? `Missing permission to ${actionName}`
              : `Missing permission for this ${triggerForm ? "trigger" : "action"}`
            : null;
  const currentProblem = saved && (problem(saved) ?? savedHint);
  // The server lets nobody but its owner sign in to an account again, and adds the organize access
  // only to an account whose identity Google has confirmed.
  const needsNew = ({ id, google: credential }: PickerAccount) =>
    needsNewAccount.has(id) ||
    (!!credential &&
      (isColleaguesGoogleAccount(credential) ||
        (GMAIL_ORGANIZE_ACTIONS.has(actionKey) &&
          credential.gmail_organize_upgrade_ready === false &&
          !hasGoogleOAuthCredentialScopes(credential, [
            GOOGLE_GMAIL_MODIFY_SCOPE,
          ]))));
  const connect = (credentialId?: string, setAccount = false) => {
    if (entry.oauthProvider === "microsoft") {
      begin();
      void microsoftConnect.connect(
        accounts.find((item) => item.id === credentialId)?.microsoft,
        microsoftProfile,
        entry.requiredScopes,
      );
      return;
    }
    if (entry.oauthProvider !== "google") {
      window.open(
        `/integrations/${encodeURIComponent(entry.id)}`,
        "_blank",
        "noopener,noreferrer",
      );
      return;
    }
    const account = accounts.find((item) => item.id === credentialId);
    if (account?.accountRecorded === false && !setAccount) {
      setConfirmAccount(account.id);
      return;
    }
    // A plain reconnect gives back only the access that the account had.
    const hasAccess =
      !!account?.google &&
      account.fit !== "no" &&
      getGoogleOAuthCredentialScopesGranted(account.google).length > 0;
    const scopeProfile =
      entry.id === "gmail"
        ? GMAIL_ORGANIZE_ACTIONS.has(actionKey)
          ? "gmail_organize"
          : sendsGmail(actionKey)
            ? answers(credentialId)
              ? "gmail_read_send"
              : "gmail_send"
            : "gmail"
        : (entry.oauthScopeProfile ?? entry.id);
    void googleConnect.connect({
      integrationId: entry.id,
      scopeProfile: hasAccess ? undefined : scopeProfile,
      credentialId,
      setAccount,
      onConnected: begin(),
    });
  };
  return (
    <div className="ph-no-capture space-y-2" data-private data-account-field>
      {oauth.isError ? (
        <p className="text-xs text-amber-600 dark:text-amber-300">
          Could not load {entry.name} accounts.
        </p>
      ) : value && !saved && !(updatesEnabled && oauth.isFetching) ? (
        <p className="text-xs text-amber-600 dark:text-amber-300">
          Saved account is no longer connected. Pick another below.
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
            if (inPlace) connect();
            else window.open("/integrations", "_blank", "noopener,noreferrer");
            return;
          }
          if (updatesEnabled && selected.startsWith(RECONNECT_PREFIX)) {
            const account = accounts.find(
              (item) => item.id === selected.slice(RECONNECT_PREFIX.length),
            );
            connect(!account || needsNew(account) ? undefined : account.id);
            return;
          }
          picked();
          onChange(selected);
        }}
      >
        <SelectTrigger
          {...requiredAria}
          className={cn(
            "nopan max-md:min-h-10",
            google ? "data-[placeholder]:text-muted-foreground" : "text-xs",
            saved?.account && accountTriggerClass,
            updatesEnabled && currentProblem && "border-warning",
            updatesEnabled &&
              !value &&
              !accounts.length &&
              !oauth.isError &&
              "border-destructive",
          )}
          aria-label={`${entry.name} account${saved?.google ? ` ${oauthAccountLabel(saved.google, [])}` : ""}${updatesEnabled && currentProblem ? `: ${currentProblem}` : updatesEnabled && !value && !accounts.length && !oauth.isError ? `: No ${entry.name} account connected` : ""}`}
        >
          <SelectValue
            placeholder={
              updatesEnabled && !accounts.length && !oauth.isError ? (
                <span className="flex items-center gap-1.5">
                  <ExclamationTriangleIcon className="size-3.5 text-destructive" />
                  No {entry.name} account connected
                </span>
              ) : google ? (
                "Choose an account"
              ) : (
                `Select a ${entry.name} account`
              )
            }
          >
            {saved && (saved.account || updatesEnabled) ? (
              <span className="flex min-w-0 items-center gap-1.5">
                {updatesEnabled && currentProblem ? (
                  <span
                    role="img"
                    aria-label={currentProblem}
                    title={currentProblem}
                  >
                    <ExclamationTriangleIcon className="size-3.5 text-warning" />
                  </span>
                ) : null}
                {saved.account ? (
                  <PickerIdentity
                    account={saved.account}
                    google={saved.google}
                    closed
                  />
                ) : (
                  <span className="truncate">{saved.label}</span>
                )}
              </span>
            ) : undefined}
          </SelectValue>
        </SelectTrigger>
        <SelectContent
          className="ph-no-capture w-[var(--radix-select-trigger-width)]"
          data-private
        >
          {accounts.map((account) => {
            const hint = accountHint(account, actionKey, triggerForm);
            const accountProblem = problem(account);
            const detail = updatesEnabled
              ? (accountProblem ?? hint ?? account.providerHint)
              : (hint ?? account.providerHint);
            if (updatesEnabled && accountProblem) {
              const blocked = needsNewAccount.has(account.id)
                ? null
                : reconnectBlocked(account);
              return (
                <CustomSelectItem
                  key={account.id}
                  value={`${RECONNECT_PREFIX}${account.id}`}
                  disabled={
                    account.organizeUnavailable ||
                    blocked !== null ||
                    (entry.oauthProvider === "google"
                      ? !canAuthorize
                      : entry.oauthProvider === "microsoft" &&
                        !canAuthorizeMicrosoft)
                  }
                  textValue={stripBidiIsolates(
                    account.account?.credential_name || account.label,
                  )}
                >
                  <div className="flex w-full items-start gap-2">
                    <ExclamationTriangleIcon className="mt-0.5 size-3.5 shrink-0 text-warning" />
                    <div className="min-w-0 flex-1">
                      <SelectItemText>
                        {account.account ? (
                          <PickerIdentity
                            account={account.account}
                            google={account.google}
                          />
                        ) : (
                          account.label
                        )}
                      </SelectItemText>
                      <p className="text-xs text-muted-foreground">
                        {accountProblem}
                        {blocked ? `. ${blocked}` : null}
                      </p>
                      {account.providerHint ? (
                        <p className="text-xs text-muted-foreground">
                          {account.providerHint}
                        </p>
                      ) : null}
                    </div>
                    <span className="text-xs underline">
                      {needsNew(account)
                        ? "Connect a new account"
                        : entry.oauthProvider === "google" ||
                            entry.oauthProvider === "microsoft"
                          ? "Reconnect"
                          : "Reconnect on Integrations"}
                    </span>
                  </div>
                </CustomSelectItem>
              );
            }
            return (
              <CustomSelectItem
                {...itemProps}
                key={account.id}
                value={account.id}
                disabled={!account.active || account.fit === "no"}
                textValue={stripBidiIsolates(
                  account.account?.credential_name || account.label,
                )}
              >
                <div className="w-full min-w-0 space-y-0.5">
                  <p className="text-sm font-medium">
                    <SelectItemText>
                      {account.account ? (
                        <PickerIdentity
                          account={account.account}
                          google={account.google}
                        />
                      ) : (
                        account.label
                      )}
                    </SelectItemText>
                  </p>
                  {detail ? (
                    <p className="text-xs text-muted-foreground">{detail}</p>
                  ) : null}
                </div>
              </CustomSelectItem>
            );
          })}
          {google && <SelectSeparator />}
          <SelectItem
            className="min-h-10"
            value={CONNECT_OPTION}
            disabled={
              inPlace &&
              (entry.oauthProvider === "google"
                ? !canAuthorize || oauth.organizeUnavailable
                : entry.oauthProvider === "microsoft" && !canAuthorizeMicrosoft)
            }
          >
            {google ? (
              <span className="flex items-center gap-2 font-medium">
                <PlusIcon />
                {canAuthorize
                  ? "Connect a Google account"
                  : "Connect a Google account (admin required)"}
              </span>
            ) : updatesEnabled ? (
              `Connect ${entry.name === "Outlook" ? "an" : "a"} ${entry.name} account`
            ) : (
              "Connect another account"
            )}
          </SelectItem>
        </SelectContent>
      </Select>
      <SharedMailboxPermissionDialog {...microsoftConnect.confirmation} />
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

function IntegrationAccountPicker(props: Props) {
  if (props.entry.oauthProvider) return <OAuthAccountPicker {...props} />;
  return <ConnectionIdField {...props} />;
}

export { IntegrationAccountPicker, OAuthAccountPicker };
