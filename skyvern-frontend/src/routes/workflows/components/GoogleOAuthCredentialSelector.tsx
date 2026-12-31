import { useGoogleConnectInPlace } from "@/hooks/useGoogleConnectInPlace";
import { usePickerConnection } from "@/components/google-account/usePickerConnection";
import {
  PickerIdentity,
  accountTriggerClass,
} from "@/components/google-account/AccountIdentity";
import { stripBidiIsolates } from "@/util/bidiText";
import { cn } from "@/util/utils";
import { useEffect, useState } from "react";
import { useRequiredFieldAria } from "@/routes/workflows/editor/nodes/RequiredField";
import { useWorkflowScopeReadOnly } from "@/routes/workflows/editor/WorkflowScopeContext";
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
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { useHasCapability } from "@/store/PageSlots";
import {
  getDefaultGoogleOAuthCredentialId,
  hasGoogleOAuthCredentialScopes,
  isColleaguesGoogleAccount,
  isGoogleOAuthCredentialActive,
  oauthAccountLabel,
  useGoogleOAuthCredentials,
} from "@/hooks/useGoogleOAuthCredentials";
import { useOAuthCredentialAutoFill } from "@/routes/workflows/editor/hooks/useOAuthCredentialAutoFill";
import { PlusIcon } from "@radix-ui/react-icons";
import {
  GOOGLE_GMAIL_REQUIRED_SCOPES,
  GOOGLE_GMAIL_SEND_REQUIRED_SCOPES,
  GOOGLE_GMAIL_MODIFY_SCOPE,
  GOOGLE_DRIVE_FILE_SCOPE,
  GOOGLE_DRIVE_REQUIRED_SCOPES,
} from "@/util/googleScopes";

type Props = {
  nodeId: string;
  value: string;
  onChange: (value: string) => void;
  requiredScopes: readonly string[];
  optional?: boolean;
  disabled?: boolean;
  ariaLabel?: string;
  // The step holds an account of a retired kind, so nothing is picked for the user.
  savedAccountRetired?: boolean;
  // Offer only accounts the server reports as able to send mail, and never pick one for the user.
  gmailSendOnly?: boolean;
};

const ADVANCED_OPTION = "__advanced__";
const SETTINGS_OPTION = "__settings__";
const NONE_OPTION = "__none__";

function GoogleOAuthCredentialSelector({
  nodeId,
  value,
  onChange,
  requiredScopes,
  optional = false,
  gmailSendOnly = false,
  disabled: disabledByStep = false,
  ariaLabel,
  savedAccountRetired = false,
}: Readonly<Props>) {
  const requiredAria = useRequiredFieldAria();
  const readOnly = useWorkflowScopeReadOnly();
  const disabled = disabledByStep || readOnly;
  const {
    credentials: allCredentials,
    isLoading,
    isFetching,
    isSuccess,
  } = useGoogleOAuthCredentials({ includeEmail: true });
  const canAuthorize = useHasCapability("google_oauth.authorize");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [clearedReadAccessNode, setClearedReadAccessNode] = useState<
    string | null
  >(null);
  const requiresOrganize = requiredScopes.includes(GOOGLE_GMAIL_MODIFY_SCOPE);
  const credentials = allCredentials.filter(
    (credential) =>
      isGoogleOAuthCredentialActive(credential) &&
      hasGoogleOAuthCredentialScopes(credential, requiredScopes) &&
      (!requiresOrganize || credential.gmail_organize_available === true) &&
      (!gmailSendOnly || credential.gmail_send_ready === true),
  );

  // If the value looks like a Jinja template, default to advanced mode
  const isTemplateValue = value.includes("{{") || value.includes("{%");
  const templatesAllowed = !gmailSendOnly;
  const useAdvanced =
    templatesAllowed &&
    !savedAccountRetired &&
    (showAdvanced || isTemplateValue);

  const hasCredentials = credentials.length > 0;
  // A failed lookup also leaves an empty list, so only a loaded list can show there is no account.
  const noUsableAccount = !value && isSuccess && !hasCredentials;
  const isKnownCredential = credentials.some((c) => c.id === value);
  // The saved id may point at a connection that still exists but is expired
  // ("needs reconnect"). Re-auth-in-place keeps the same id, so the block keeps
  // working once the account is reconnected — no need to repoint.
  const savedCredentialNeedsReconnect =
    !!value &&
    !isKnownCredential &&
    allCredentials.some(
      (c) => c.id === value && !isGoogleOAuthCredentialActive(c),
    );
  const savedCredentialCannotSend =
    gmailSendOnly &&
    !!value &&
    !isKnownCredential &&
    allCredentials.some(
      (c) => c.id === value && isGoogleOAuthCredentialActive(c),
    );
  const savedAccount = allCredentials.find(
    (credential) => credential.id === value,
  );
  // Then the server refuses a sign-in for it as well.
  const organizeOff =
    requiresOrganize &&
    allCredentials.length > 0 &&
    !allCredentials.some(
      (credential) => credential.gmail_organize_available === true,
    );
  const organizeUnavailable = organizeOff && !savedAccountRetired;
  const savedAccountMissingOrganize =
    requiresOrganize &&
    !!savedAccount &&
    isGoogleOAuthCredentialActive(savedAccount) &&
    !hasGoogleOAuthCredentialScopes(savedAccount, requiredScopes);
  const showOrganizeAccessHint =
    !organizeUnavailable &&
    (savedAccountMissingOrganize ||
      (requiresOrganize &&
        !value &&
        !savedAccountRetired &&
        !hasCredentials &&
        allCredentials.some(isGoogleOAuthCredentialActive)));
  const requiresReadAccess = GOOGLE_GMAIL_REQUIRED_SCOPES.some((scope) =>
    requiredScopes.includes(scope),
  );
  const { begin, filled, picked, itemProps, waits, connecting } =
    usePickerConnection({
      nodeId,
      value,
      onChange,
      isUsable: (id) =>
        isFetching ||
        !isSuccess ||
        !allCredentials.some((credential) => credential.id === id)
          ? undefined
          : credentials.some((credential) => credential.id === id),
      disabled: disabled || useAdvanced,
    });
  const { connect } = useGoogleConnectInPlace();
  const [reconnectReadId, setReconnectReadId] = useState<string>();
  const start = (credentialId?: string) => {
    if (disabled || !canAuthorize) return;
    const drive =
      requiredScopes.includes(GOOGLE_DRIVE_FILE_SCOPE) ||
      requiredScopes.includes(GOOGLE_DRIVE_REQUIRED_SCOPES[0]);
    const send = requiredScopes.includes(GOOGLE_GMAIL_SEND_REQUIRED_SCOPES[0]);
    const integrationId = drive
      ? "google_drive"
      : requiresOrganize || send || requiresReadAccess
        ? "gmail"
        : "google_sheets";
    const scopeProfile = requiresOrganize
      ? "gmail_organize"
      : send
        ? requiresReadAccess
          ? "gmail_read_send"
          : "gmail_send"
        : integrationId;
    const reconnected = allCredentials.find(
      (credential) => credential.id === credentialId,
    );
    const hasAccess =
      !!reconnected &&
      hasGoogleOAuthCredentialScopes(reconnected, requiredScopes);
    void connect({
      integrationId,
      scopeProfile: hasAccess ? undefined : scopeProfile,
      credentialId,
      onConnected: begin(),
    });
  };
  const savedAccountMissingRead =
    gmailSendOnly &&
    requiresReadAccess &&
    !!savedAccount &&
    isGoogleOAuthCredentialActive(savedAccount) &&
    savedAccount.gmail_send_ready === true &&
    hasGoogleOAuthCredentialScopes(
      savedAccount,
      GOOGLE_GMAIL_SEND_REQUIRED_SCOPES,
    ) &&
    !hasGoogleOAuthCredentialScopes(savedAccount, GOOGLE_GMAIL_REQUIRED_SCOPES);
  const showReadAccessWarning =
    savedAccountMissingRead ||
    (gmailSendOnly &&
      requiresReadAccess &&
      !value &&
      !savedAccountRetired &&
      clearedReadAccessNode === nodeId);

  useEffect(() => {
    if (
      disabled ||
      isLoading ||
      isFetching ||
      !savedAccountMissingRead ||
      savedAccountRetired
    )
      return;
    setClearedReadAccessNode(nodeId);
    setReconnectReadId(value);
    onChange("");
  }, [
    disabled,
    isLoading,
    isFetching,
    savedAccountMissingRead,
    value,
    savedAccountRetired,
    nodeId,
    onChange,
  ]);
  const firstValidId = getDefaultGoogleOAuthCredentialId(credentials);
  const needsAutoFill =
    !waits &&
    !optional &&
    !gmailSendOnly &&
    !showAdvanced &&
    !savedAccountRetired &&
    !connecting &&
    !value;

  useOAuthCredentialAutoFill({
    nodeId,
    field: "credentialId:google",
    value,
    firstValidId,
    needsAutoFill,
    isLoading,
    isFetching,
    onChange: (id) => {
      filled(id);
      onChange(id);
    },
  });

  const handlePickerValueChange = (selected: string) => {
    if (disabled) return;
    if (selected === SETTINGS_OPTION) {
      start();
      return;
    }
    picked();
    if (selected === NONE_OPTION) {
      onChange("");
      return;
    }
    if (selected === ADVANCED_OPTION) {
      setShowAdvanced(true);
      if (savedAccountRetired) onChange("");
      return;
    }

    setClearedReadAccessNode(null);

    onChange(selected);
  };

  const handleUseAccountPicker = () => {
    setShowAdvanced(false);

    // Clear templates so view can switch from advanced editor back to picker.
    if (isTemplateValue) {
      onChange("");
    }
  };

  const selected = credentials.find((item) => item.id === value);
  const lapsedAccount =
    savedAccount ??
    (showReadAccessWarning
      ? allCredentials.find((item) => item.id === reconnectReadId)
      : undefined);
  // An account that this person cannot sign in to again is replaced by a new one.
  const reconnectId =
    !lapsedAccount ||
    isColleaguesGoogleAccount(lapsedAccount) ||
    lapsedAccount.account_recorded === false ||
    (requiresOrganize &&
      lapsedAccount.gmail_organize_upgrade_ready === false &&
      !hasGoogleOAuthCredentialScopes(lapsedAccount, requiredScopes))
      ? undefined
      : lapsedAccount.id;
  const reconnectButton = (
    <button
      type="button"
      className="underline max-md:min-h-10"
      disabled={!canAuthorize || disabled}
      onClick={() => start(reconnectId)}
    >
      {reconnectId ? "Reconnect" : "Connect a Google account"}
    </button>
  );
  if (isLoading) {
    return <Skeleton data-account-field="loading" className="h-9 w-full" />;
  }

  return (
    <div data-account-field className="space-y-2">
      {useAdvanced ? (
        <>
          <WorkflowBlockInputTextarea
            {...requiredAria}
            name="credentialId:google"
            nodeId={nodeId}
            value={value}
            onChange={onChange}
            placeholder="{{ google_credential_id }}"
            className="nopan text-xs"
            disabled={disabled}
            aria-label={ariaLabel}
          />
          <button
            type="button"
            disabled={disabled}
            onClick={handleUseAccountPicker}
            className="text-xs text-muted-foreground underline hover:text-tertiary-foreground max-md:min-h-10 max-md:text-[13px]"
          >
            Use account picker
          </button>
        </>
      ) : (
        <>
          {organizeUnavailable ? (
            <p role="alert" className="text-xs text-muted-foreground">
              Gmail organization is unavailable for Google accounts.
            </p>
          ) : showOrganizeAccessHint ? (
            <p role="alert" className="text-xs text-muted-foreground">
              {reconnectButton} and allow email organization, or pick another
              account.
            </p>
          ) : showReadAccessWarning ? (
            <p
              role="alert"
              className="rounded-md border border-amber-300 bg-amber-100 px-2 py-1 text-[0.7rem] text-amber-700 dark:border-amber-600/40 dark:bg-amber-900/20 dark:text-amber-200"
            >
              Saved Google account is missing read access, which replying needs.{" "}
              {reconnectButton} with read access, or pick another account.
            </p>
          ) : savedCredentialCannotSend ? (
            <p className="rounded-md border border-amber-300 bg-amber-100 px-2 py-1 text-[0.7rem] text-amber-700 dark:border-amber-600/40 dark:bg-amber-900/20 dark:text-amber-200">
              Saved Google account cannot send email. {reconnectButton} to
              enable sending, or pick another account.
            </p>
          ) : savedCredentialNeedsReconnect ? (
            <p className="rounded-md border border-amber-300 bg-amber-100 px-2 py-1 text-[0.7rem] text-amber-700 dark:border-amber-600/40 dark:bg-amber-900/20 dark:text-amber-200">
              Saved Google account needs to be reconnected. {reconnectButton}
            </p>
          ) : value && hasCredentials && !isKnownCredential ? (
            <p className="rounded-md border border-amber-300 bg-amber-100 px-2 py-1 text-[0.7rem] text-amber-700 dark:border-amber-600/40 dark:bg-amber-900/20 dark:text-amber-200">
              Saved Google account is no longer connected. Pick another below.
            </p>
          ) : null}

          <Select
            value={value}
            onValueChange={handlePickerValueChange}
            disabled={disabled}
          >
            <SelectTrigger
              {...requiredAria}
              className={cn(
                "nopan ph-no-capture data-[placeholder]:text-muted-foreground max-md:min-h-10",
                selected && accountTriggerClass,
              )}
              data-private
              aria-label={
                selected
                  ? [ariaLabel, oauthAccountLabel(selected, [])]
                      .filter(Boolean)
                      .join(" ")
                  : ariaLabel
              }
            >
              <SelectValue placeholder="Choose an account">
                {selected ? (
                  <PickerIdentity closed account={selected} google={selected} />
                ) : undefined}
              </SelectValue>
            </SelectTrigger>
            <SelectContent
              className="ph-no-capture w-[var(--radix-select-trigger-width)]"
              data-private
            >
              {optional || gmailSendOnly ? (
                <SelectItem className="max-md:min-h-10" value={NONE_OPTION}>
                  No Google account
                </SelectItem>
              ) : null}

              {credentials.map((cred) => (
                <CustomSelectItem
                  {...itemProps}
                  key={cred.id}
                  textValue={stripBidiIsolates(cred.credential_name)}
                  className="min-h-[52px] [&>span:last-child]:w-full [&>span:last-child]:min-w-0"
                  value={cred.id}
                >
                  <SelectItemText>
                    <PickerIdentity account={cred} google={cred} />
                  </SelectItemText>
                </CustomSelectItem>
              ))}

              <SelectSeparator />
              <SelectItem
                className="min-h-10 font-medium"
                value={SETTINGS_OPTION}
                disabled={!canAuthorize || organizeOff}
              >
                <div className="flex items-center gap-2">
                  <PlusIcon className="size-4" />
                  <span>
                    {canAuthorize
                      ? "Connect a Google account"
                      : "Connect a Google account (admin required)"}
                  </span>
                </div>
              </SelectItem>

              {templatesAllowed ? (
                <SelectItem
                  className="min-h-10 text-muted-foreground"
                  value={ADVANCED_OPTION}
                >
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-xs">{"{{}}"}</span>
                    <span>Use template expression</span>
                  </div>
                </SelectItem>
              ) : null}
            </SelectContent>
          </Select>
          {noUsableAccount &&
          !showOrganizeAccessHint &&
          !organizeUnavailable ? (
            <p className="text-xs text-muted-foreground">
              {allCredentials.some(isGoogleOAuthCredentialActive)
                ? "None of your Google accounts has the access this block needs."
                : "No Google account connected yet."}{" "}
              {canAuthorize ? (
                <button
                  type="button"
                  className="underline max-md:min-h-10"
                  disabled={disabled}
                  onClick={() => start()}
                >
                  Connect a Google account
                </button>
              ) : (
                "An admin can connect one."
              )}
            </p>
          ) : null}
        </>
      )}
    </div>
  );
}

export { GoogleOAuthCredentialSelector };
