import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneCard,
  type PhoneCardSelection,
  PhoneCardIcon,
  PhoneCardMeta,
} from "@/components/phone/PhoneList";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { RowActionsKebab, type RowActionItem } from "@/components/RowActions";
import { useHasCapability } from "@/store/PageSlots";
import { FolderIcon } from "@/components/icons/FolderIcon";
import { KeyIcon } from "@/components/icons/KeyIcon";
import { copyRowAction } from "@/routes/browserSessions/copyRowAction";
import {
  isCreditCardCredential,
  isPasswordCredential,
  isSecretCredential,
  type CredentialApiResponse,
  type CredentialTotpCodeResponse,
} from "@/api/types";
import { getClient } from "@/api/AxiosClient";
import { WorkflowCreatorLabel } from "@/routes/workflows/components/WorkflowCreatorLabel";
import { useCreatorColumnEnabled } from "@/store/WorkflowCreatorContext";
import { SelectionCheckbox } from "@/components/SelectionCheckbox";
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  CardStackIcon,
  LockClosedIcon,
  TrashIcon,
  CopyIcon,
  EyeNoneIcon,
  EyeOpenIcon,
  ExclamationTriangleIcon,
  ExternalLinkIcon,
  Pencil1Icon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { DeleteCredentialButton } from "./DeleteCredentialButton";
import { CredentialFolderSelector } from "./CredentialFolderSelector";
import { getHostname } from "@/util/getHostname";
import { CredentialsModal } from "./CredentialsModal";
import { credentialTypeToModalType } from "./useCredentialModalState";
import { SaveIcon } from "@/components/icons/SaveIcon";
import { OnePasswordIcon } from "@/components/icons/OnePasswordIcon";
import { useCredentialTestStore } from "@/store/useCredentialTestStore";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { toast } from "@/components/ui/use-toast";
import { copyText } from "@/util/copyText";
import { cn } from "@/util/utils";
import { getCredentialErrorMessage } from "./authenticatorSaveError";
import { useCredentialAuthenticatorSupport } from "./CredentialAuthenticatorSupportContext";

type Props = {
  credential: CredentialApiResponse;
  folderName?: string;
  onStartBackgroundTest?: (
    credentialId: string,
    url: string,
    userContext?: string,
  ) => void;
  index?: number;
  selected?: boolean;
  hasSelection?: boolean;
  onSelect?: (index: number, shiftKey: boolean) => void;
};

function formatTotpCode(code: string): string {
  const splitAt = Math.ceil(code.length / 2);
  return `${code.slice(0, splitAt)} ${code.slice(splitAt)}`;
}

function CredentialTotpCodePreview({ credentialId }: { credentialId: string }) {
  const credentialGetter = useCredentialGetter();
  const isMountedRef = useRef(true);
  const [totpCode, setTotpCode] = useState<CredentialTotpCodeResponse | null>(
    null,
  );
  const [secondsRemaining, setSecondsRemaining] = useState<number | null>(null);
  const [expiresAt, setExpiresAt] = useState<number | null>(null);
  const [isCodeVisible, setIsCodeVisible] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (expiresAt === null) {
      return;
    }

    const updateRemaining = () => {
      const nextSecondsRemaining = Math.max(
        0,
        Math.ceil((expiresAt - Date.now()) / 1000),
      );
      if (nextSecondsRemaining <= 0) {
        setTotpCode(null);
        setSecondsRemaining(null);
        setExpiresAt(null);
        setIsCodeVisible(false);
        setError("2FA code expired. Refresh to load a new code.");
        return;
      }
      setSecondsRemaining(nextSecondsRemaining);
    };

    updateRemaining();
    const interval = window.setInterval(updateRemaining, 1000);
    return () => window.clearInterval(interval);
  }, [expiresAt]);

  const fetchTotpCode = async ({
    reveal = true,
  }: { reveal?: boolean } = {}) => {
    setIsLoading(true);
    setError(null);
    try {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.get<CredentialTotpCodeResponse>(
        `/credentials/${credentialId}/totp-code`,
      );
      if (!isMountedRef.current) {
        return;
      }
      setTotpCode(response.data);
      setSecondsRemaining(response.data.seconds_remaining);
      setExpiresAt(Date.now() + response.data.seconds_remaining * 1000);
      setIsCodeVisible(reveal);
    } catch (caught) {
      if (!isMountedRef.current) {
        return;
      }
      setTotpCode(null);
      setSecondsRemaining(null);
      setExpiresAt(null);
      setIsCodeVisible(false);
      setError(getCredentialErrorMessage(caught) ?? "Unable to load code");
    } finally {
      if (isMountedRef.current) {
        setIsLoading(false);
      }
    }
  };

  const hasValidTotpCode =
    totpCode !== null && secondsRemaining !== null && secondsRemaining > 0;
  const visibleTotpCode =
    isCodeVisible && hasValidTotpCode ? totpCode.code : null;
  const canCopyCode = Boolean(visibleTotpCode);

  const handleToggleCodeVisibility = () => {
    if (isCodeVisible) {
      setIsCodeVisible(false);
      return;
    }

    if (hasValidTotpCode) {
      setIsCodeVisible(true);
      return;
    }

    void fetchTotpCode();
  };

  const handleCopyCode = async () => {
    if (!visibleTotpCode) {
      return;
    }
    // Display formatting adds spacing; copy the raw code for paste targets.
    const copied = await copyText(visibleTotpCode);
    toast({
      title: copied ? "Copied code" : "Copy failed",
      description: copied
        ? "The current 2FA code was copied to your clipboard."
        : "Could not copy the current 2FA code.",
      variant: copied ? "success" : "destructive",
    });
  };

  return (
    <div className="space-y-1">
      <div className="flex min-h-6 items-center gap-2 max-lg:flex-wrap max-md:justify-center max-md:[&_.text-xs]:text-[13px] max-md:[&_button]:size-10">
        <span
          className={cn(
            "inline-block min-w-[5.75rem] font-mono text-sm tabular-nums text-foreground",
            !isCodeVisible && "text-muted-foreground",
          )}
        >
          {isCodeVisible && totpCode
            ? formatTotpCode(totpCode.code)
            : "••••••••"}
        </span>
        <span
          className={cn(
            "inline-block w-7 text-right text-xs text-slate-400",
            (!isCodeVisible || !hasValidTotpCode) && "invisible",
          )}
        >
          {secondsRemaining ?? 0}s
        </span>
        <TooltipProvider delayDuration={200}>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                size="icon"
                variant="tertiary"
                className="h-6 w-6"
                onClick={handleToggleCodeVisibility}
                disabled={isLoading}
                aria-label={isCodeVisible ? "Hide 2FA code" : "Show 2FA code"}
              >
                {isCodeVisible ? (
                  <EyeNoneIcon className="size-3.5" />
                ) : (
                  <EyeOpenIcon className="size-3.5" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent>
              {isCodeVisible ? "Hide 2FA code" : "Show 2FA code"}
            </TooltipContent>
          </Tooltip>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                size="icon"
                variant="tertiary"
                className="h-6 w-6"
                onClick={() => void fetchTotpCode({ reveal: isCodeVisible })}
                disabled={isLoading}
                aria-label="Refresh 2FA code"
              >
                <ReloadIcon
                  className={cn("size-3.5", isLoading && "animate-spin")}
                />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Refresh 2FA code</TooltipContent>
          </Tooltip>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                size="icon"
                variant="tertiary"
                className="h-6 w-6"
                onClick={handleCopyCode}
                disabled={!canCopyCode}
                aria-label="Copy 2FA code"
              >
                <CopyIcon className="size-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Copy 2FA code</TooltipContent>
          </Tooltip>
        </TooltipProvider>
      </div>
      {error && <p className="text-xs text-destructive">{error}</p>}
    </div>
  );
}

function CredentialItem({
  credential,
  folderName,
  onStartBackgroundTest,
  index = -1,
  selected = false,
  hasSelection = false,
  onSelect,
}: Props) {
  const { additionalTwoFactorMethods = [] } =
    useCredentialAuthenticatorSupport();
  const isPhone = useIsBelowMd();
  const [editModalOpen, setEditModalOpen] = useState(false);
  const showCreator = useCreatorColumnEnabled();
  const activeTest = useCredentialTestStore((s) =>
    s.activeTest?.credentialId === credential.credential_id
      ? s.activeTest
      : null,
  );
  const credentialData = credential.credential;
  const modalType = credentialTypeToModalType(credential.credential_type);
  // Offer re-save for any credential that already has a saved profile, not only ones
  // flagged with the save-session intent.
  const canResaveSession = Boolean(
    credential.save_browser_session_intent || credential.browser_profile_id,
  );
  const handleResaveSession = () => {
    if (credential.tested_url && onStartBackgroundTest) {
      onStartBackgroundTest(
        credential.credential_id,
        credential.tested_url,
        credential.user_context ?? undefined,
      );
    } else {
      // No URL on record to test against — fall back to the editor where it's entered.
      setEditModalOpen(true);
    }
  };
  const getTotpTypeDisplay = (totpType: string) => {
    switch (totpType) {
      case "authenticator":
        return "Authenticator App";
      case "email":
        return "Email";
      case "text":
        return "Text Message";
      case "none":
        return "";
      default:
        return (
          additionalTwoFactorMethods.find(({ value }) => value === totpType)
            ?.label ?? ""
        );
    }
  };

  const editModal = (
    <CredentialsModal
      isOpen={editModalOpen}
      onOpenChange={setEditModalOpen}
      editingCredential={credential}
      overrideType={modalType}
      onStartBackgroundTest={onStartBackgroundTest}
    />
  );
  if (isPhone) {
    return (
      <>
        <CredentialPhoneCard
          credential={credential}
          selection={
            onSelect && index >= 0
              ? {
                  active: hasSelection,
                  selected,
                  onToggle: () => onSelect(index, false),
                  label: `Select ${credential.name}`,
                }
              : undefined
          }
          folderName={folderName}
          onEdit={() => setEditModalOpen(true)}
          onResave={canResaveSession ? handleResaveSession : undefined}
          testRunId={activeTest?.workflowRunId}
          twoFactor={
            isPasswordCredential(credentialData)
              ? getTotpTypeDisplay(credentialData.totp_type)
              : undefined
          }
        />
        {editModal}
      </>
    );
  }

  let credentialDetails = null;

  if (isPasswordCredential(credentialData)) {
    credentialDetails = (
      <div className="border-l pl-5">
        <div className="flex gap-5">
          <div className="shrink-0 space-y-2">
            <p className="text-sm text-neutral-600 dark:text-slate-400">
              Username/Email
            </p>
            <p className="text-sm text-neutral-600 dark:text-slate-400">
              Password
            </p>
            {credentialData.totp_type !== "none" && (
              <p className="text-sm text-neutral-600 dark:text-slate-400">
                2FA Type
              </p>
            )}
            {credentialData.totp_type === "authenticator" && (
              <p className="text-sm text-neutral-600 dark:text-slate-400">
                2FA Code
              </p>
            )}
          </div>
          <div className="space-y-2">
            <p className="text-sm">{credentialData.username}</p>
            <p className="text-sm">{"••••••••"}</p>
            {credentialData.totp_type !== "none" && (
              <p className="text-sm">
                {getTotpTypeDisplay(credentialData.totp_type)}
              </p>
            )}
            {credentialData.totp_type === "authenticator" && (
              <CredentialTotpCodePreview
                credentialId={credential.credential_id}
              />
            )}
          </div>
        </div>
      </div>
    );
  } else if (isCreditCardCredential(credentialData)) {
    credentialDetails = (
      <div className="flex gap-5 border-l pl-5">
        <div className="flex gap-5">
          <div className="shrink-0 space-y-2">
            <p className="text-sm text-neutral-600 dark:text-slate-400">
              Card Number
            </p>
            <p className="text-sm text-neutral-600 dark:text-slate-400">
              Brand
            </p>
          </div>
        </div>
        <div className="flex gap-5">
          <div className="shrink-0 space-y-2">
            <p className="text-sm">
              {"************" + credentialData.last_four}
            </p>
            <p className="text-sm">{credentialData.brand}</p>
          </div>
        </div>
      </div>
    );
  } else if (isSecretCredential(credentialData)) {
    credentialDetails = (
      <div className="flex gap-5 border-l pl-5">
        <div className="shrink-0 space-y-2">
          <p className="text-sm text-neutral-600 dark:text-slate-400">
            Secret Value
          </p>
          {credentialData.secret_label ? (
            <p className="text-sm text-neutral-600 dark:text-slate-400">Type</p>
          ) : null}
        </div>
        <div className="space-y-2">
          <p className="text-sm">{"************"}</p>
          {credentialData.secret_label ? (
            <p className="text-sm">{credentialData.secret_label}</p>
          ) : null}
        </div>
      </div>
    );
  }

  return (
    <div
      className="group/row flex gap-5 rounded-lg bg-slate-elevation2 p-4 data-[state=selected]:ring-1 data-[state=selected]:ring-primary"
      data-state={selected ? "selected" : undefined}
    >
      {onSelect && (
        <div className="self-start pt-1">
          <SelectionCheckbox
            index={index}
            checked={selected}
            hasSelection={hasSelection}
            onSelect={onSelect}
            ariaLabel={`Select ${credential.name}`}
          />
        </div>
      )}
      <div className="w-48 space-y-2">
        <div className="flex min-w-0 items-center gap-2">
          <p className="min-w-0 flex-1 truncate" title={credential.name}>
            {credential.name}
          </p>
          {credential.vault_type === "onepassword" && (
            <span className="inline-flex shrink-0 items-center gap-1 rounded border border-amber-500/20 bg-amber-500/10 px-1.5 py-0.5 text-[10px] text-amber-700 dark:text-amber-300">
              <OnePasswordIcon className="size-3" />
              1Password
            </span>
          )}
          {credential.vault_type === "bitwarden_connected" && (
            <span className="inline-flex shrink-0 items-center rounded border border-sky-500/20 bg-sky-500/10 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
              Bitwarden
            </span>
          )}
        </div>
        {credential.vault_type === "onepassword" &&
          credential.upstream_missing_at && (
            <p className="text-xs text-amber-700 dark:text-amber-300">
              missing in 1Password
            </p>
          )}
        <p className="text-sm text-neutral-600 dark:text-slate-400">
          {credential.credential_id}
        </p>
        {activeTest && (
          <div className="flex items-center gap-1 text-xs">
            <ReloadIcon className="size-3 animate-spin text-blue-400" />
            <a
              href={`/runs/${activeTest.workflowRunId}/overview`}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1 text-blue-400 hover:text-blue-300"
            >
              Testing login
              <ExternalLinkIcon className="size-3" />
            </a>
          </div>
        )}
        {credential.browser_profile_id && (
          <div className="space-y-1 text-xs">
            <div className="flex min-w-0 items-center gap-1">
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="flex items-center text-green-400">
                      <SaveIcon className="size-4 shrink-0" />
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>Saved browser session</TooltipContent>
                </Tooltip>
              </TooltipProvider>
              {credential.tested_url && (
                <span
                  className="truncate text-muted-foreground"
                  title={
                    getHostname(credential.tested_url) ?? credential.tested_url
                  }
                >
                  {getHostname(credential.tested_url) ?? credential.tested_url}
                </span>
              )}
            </div>
            {/* Deep-links to the profile and auto-opens its Refresh dialog, so
                the user lands and sees what to do. */}
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Link
                    to={`/browser-profiles/${credential.browser_profile_id}?refresh=1`}
                    className="block w-fit text-blue-400 hover:text-blue-300"
                  >
                    Sign in again to refresh
                  </Link>
                </TooltipTrigger>
                <TooltipContent className="max-w-[250px]">
                  Opens a live browser with this saved session. Sign in again,
                  then close it to save the new session.
                </TooltipContent>
              </Tooltip>
            </TooltipProvider>
          </div>
        )}
        {canResaveSession && !credential.browser_profile_id && !activeTest && (
          <div className="flex items-center gap-1 text-xs">
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="flex items-center text-red-400">
                    <ExclamationTriangleIcon className="size-4" />
                  </span>
                </TooltipTrigger>
                <TooltipContent>Browser session was not saved</TooltipContent>
              </Tooltip>
            </TooltipProvider>
            <span className="text-red-400">Not saved</span>
          </div>
        )}
      </div>
      {credentialDetails}
      {showCreator && (
        <div className="w-40 space-y-2 border-l pl-5">
          <p className="text-sm text-neutral-600 dark:text-slate-400">
            Created By
          </p>
          <p className="text-sm">
            <WorkflowCreatorLabel
              createdBy={credential.created_by}
              placeholder="-"
            />
          </p>
        </div>
      )}
      <div className="ml-auto flex gap-1">
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <div>
                <CredentialFolderSelector
                  credentialId={credential.credential_id}
                  currentFolderId={credential.folder_id ?? null}
                />
              </div>
            </TooltipTrigger>
            <TooltipContent>Assign to Folder</TooltipContent>
          </Tooltip>
        </TooltipProvider>
        {canResaveSession && (
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  size="icon"
                  variant="tertiary"
                  className="h-8 w-9"
                  disabled={Boolean(activeTest)}
                  onClick={handleResaveSession}
                  aria-label={
                    credential.browser_profile_id
                      ? "Refresh saved session"
                      : "Retry saving session"
                  }
                >
                  <ReloadIcon className="size-5" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>
                {credential.browser_profile_id
                  ? "Refresh saved session"
                  : "Retry saving session"}
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
        )}
        {credential.vault_type !== "onepassword" &&
          credential.vault_type !== "bitwarden_connected" && (
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    size="icon"
                    variant="tertiary"
                    className="h-8 w-9"
                    onClick={() => setEditModalOpen(true)}
                    aria-label="Edit credential"
                  >
                    <Pencil1Icon className="size-5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>Edit Credential</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
        <DeleteCredentialButton credential={credential} />
      </div>
      {editModal}
    </div>
  );
}

function CredentialPhoneCard({
  credential,
  selection,
  folderName,
  onEdit,
  onResave,
  testRunId,
  twoFactor,
}: Pick<Props, "credential" | "folderName"> & {
  selection?: PhoneCardSelection;
  onEdit: () => void;
  onResave?: () => void;
  testRunId?: string | null;
  twoFactor?: string;
}) {
  const navigate = useNavigate();
  const [dialog, setDialog] = useState<"delete" | "move" | "code" | null>(null);
  const canDelete = useHasCapability("credential.delete");
  const data = credential.credential;
  const isLogin = isPasswordCredential(data);
  const isCard = isCreditCardCredential(data);
  const Icon = isLogin ? KeyIcon : isCard ? CardStackIcon : LockClosedIcon;
  const vault =
    credential.vault_type === "onepassword"
      ? "1Password"
      : credential.vault_type === "bitwarden_connected"
        ? "Bitwarden"
        : null;
  const actions: RowActionItem[] = [];
  if (!vault) {
    actions.push({
      kind: "item",
      label: "Edit",
      icon: <Pencil1Icon className="mr-2 size-4" />,
      onSelect: onEdit,
    });
  }
  actions.push({
    kind: "item",
    label: "Move to folder",
    icon: <FolderIcon className="mr-2 size-4" />,
    onSelect: () => setDialog("move"),
  });
  if (isLogin && data.totp_type === "authenticator") {
    actions.push({
      kind: "item",
      label: "View 2FA code",
      icon: <EyeOpenIcon className="mr-2 size-4" />,
      onSelect: () => setDialog("code"),
    });
  }
  if (testRunId) {
    actions.push({
      kind: "item",
      label: "View login test",
      icon: <ExternalLinkIcon className="mr-2 size-4" />,
      onSelect: () => navigate(`/runs/${testRunId}/overview`),
    });
  } else if (onResave) {
    actions.push({
      kind: "item",
      label: credential.browser_profile_id
        ? "Refresh saved session"
        : "Retry saving session",
      icon: <ReloadIcon className="mr-2 size-4" />,
      onSelect: onResave,
    });
  }
  if (credential.browser_profile_id) {
    actions.push({
      kind: "item",
      label: "Sign in again to refresh",
      icon: <ExternalLinkIcon className="mr-2 size-4" />,
      onSelect: () =>
        navigate(
          `/browser-profiles/${credential.browser_profile_id}?refresh=1`,
        ),
    });
  }
  actions.push(copyRowAction("Copy credential ID", credential.credential_id), {
    kind: "item",
    label: "Delete",
    icon: <TrashIcon className="mr-2 size-4" />,
    destructive: true,
    denied: canDelete
      ? undefined
      : { reason: "You don’t have permission to delete credentials." },
    onSelect: () => setDialog("delete"),
  });
  return (
    <>
      <PhoneCard
        className="[overflow-wrap:anywhere]"
        selection={selection}
        title={credential.name}
        onOpen={vault ? undefined : onEdit}
        leading={
          <PhoneCardIcon>
            <Icon className="size-[18px]" />
          </PhoneCardIcon>
        }
        trailing={
          <RowActionsKebab
            ariaLabel={`Actions for ${credential.name}`}
            items={actions}
          />
        }
      >
        <span>
          {isLogin
            ? data.username
            : isCard
              ? `${data.brand} •••• ${data.last_four}`
              : data.secret_label || "••••••••"}
        </span>
        {(folderName || twoFactor || vault) && (
          <PhoneCardMeta>
            {folderName && (
              <span className="min-w-0">
                <span className="whitespace-normal">
                  <FolderIcon className="mr-1.5 inline size-3.5" />
                  {folderName}
                </span>
              </span>
            )}
            {twoFactor && (
              <span className="min-w-0">
                <span className="whitespace-normal">{twoFactor} 2FA</span>
              </span>
            )}
            {vault && (
              <span>
                {vault}
                {credential.upstream_missing_at ? " · Missing" : ""}
              </span>
            )}
          </PhoneCardMeta>
        )}
        {testRunId ? (
          <span>Testing login…</span>
        ) : (
          onResave &&
          (credential.browser_profile_id ? (
            <span>Session saved</span>
          ) : (
            <span className="text-destructive-text">Session not saved</span>
          ))
        )}
      </PhoneCard>
      {dialog === "move" && (
        <CredentialFolderSelector
          credentialId={credential.credential_id}
          currentFolderId={credential.folder_id ?? null}
          dialog={{ open: true, onOpenChange: () => setDialog(null) }}
        />
      )}
      <DeleteCredentialButton
        credential={credential}
        dialog={{
          open: dialog === "delete",
          onOpenChange: (open) => setDialog(open ? "delete" : null),
        }}
      />
      <Dialog
        open={dialog === "code"}
        onOpenChange={(open) => setDialog(open ? "code" : null)}
      >
        <DialogContent
          aria-describedby={undefined}
          className="ph-no-capture px-4"
        >
          <DialogTitle className="text-center">
            2FA code for {credential.name}
          </DialogTitle>
          <CredentialTotpCodePreview credentialId={credential.credential_id} />
        </DialogContent>
      </Dialog>
    </>
  );
}

export { CredentialItem };
