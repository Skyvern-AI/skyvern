import { useId } from "react";
import {
  CheckIcon,
  PlusIcon,
  ReloadIcon,
  UpdateIcon,
} from "@radix-ui/react-icons";
import type { GoogleOAuthCredential } from "@/api/types";
import { AdminOnlyTooltip } from "@/components/AdminOnlyTooltip";
import { adminOnlyReason } from "@/components/adminOnlyReason";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { GOOGLE_GMAIL_MODIFY_SCOPE } from "@/util/googleScopes";
import {
  googleCredentialGmailCapabilities,
  hasGoogleOAuthCredentialScopes,
  isColleaguesGoogleAccount,
  type GmailCapability,
} from "@/hooks/useGoogleOAuthCredentials";
import { cn } from "@/util/utils";

const CAPABILITIES = [
  {
    id: "read",
    label: "Read inbox",
    description: "Find verification codes and sign-in links.",
  },
  {
    id: "send",
    label: "Send email",
    description: "Let agents send email from this address.",
  },
] as const;

const PILL =
  "inline-flex items-center gap-1.5 whitespace-nowrap rounded-md border px-2 py-0.5 text-xs";
const PILL_GRANTED =
  "border-green-500/20 bg-green-500/10 text-green-700 dark:text-green-400";
const PILL_WARNING =
  "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-500";
const PILL_BUTTON =
  "transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50";

type PillsProps = {
  credential: GoogleOAuthCredential;
  pendingAction?: GmailCapability | "reconnect" | null;
  disabled?: boolean;
  // Disabled because the user lacks the permission, which the pills then explain.
  adminOnly?: boolean;
  disabledCapabilities?: Partial<Record<GmailCapability, boolean>>;
  onEnable: (capability: GmailCapability) => void;
  onReconnect?: () => void;
};

function GmailCapabilityPills({
  credential,
  pendingAction = null,
  disabled = false,
  adminOnly = false,
  disabledCapabilities,
  onEnable,
  onReconnect,
}: PillsProps) {
  const name = credential.credential_name;
  const own = !isColleaguesGoogleAccount(credential);
  const isBusy = disabled || adminOnly || pendingAction !== null;
  const reconnectPill = (label: string, ariaLabel: string, key?: string) => (
    <AdminOnlyTooltip
      key={key}
      allowed={!adminOnly}
      reason={adminOnlyReason("reconnect an account")}
    >
      <button
        type="button"
        aria-label={ariaLabel}
        disabled={isBusy}
        onClick={onReconnect}
        className={cn(PILL, PILL_BUTTON, PILL_WARNING, "hover:bg-amber-500/20")}
      >
        {pendingAction === "reconnect" ? (
          <ReloadIcon className="size-3 animate-spin" />
        ) : (
          <UpdateIcon className="size-3" />
        )}
        {label}
      </button>
    </AdminOnlyTooltip>
  );

  const enabled = googleCredentialGmailCapabilities(credential);
  return (
    <>
      {CAPABILITIES.map(({ id, label }) => {
        if (enabled[id]) {
          return (
            <span key={id} className={cn(PILL, PILL_GRANTED)}>
              <CheckIcon className="size-3" />
              {label}
            </span>
          );
        }
        if (!own) return null;
        // The server refuses to add sending to a connection with no recorded account.
        if (id === "send" && !credential.email_address) {
          return onReconnect ? (
            reconnectPill(
              "Reconnect to enable sending",
              `Reconnect ${name} to enable sending`,
              id,
            )
          ) : (
            <span key={id} className="text-xs text-muted-foreground">
              Reconnect to enable sending
            </span>
          );
        }
        return (
          <AdminOnlyTooltip
            key={id}
            allowed={!adminOnly}
            reason={adminOnlyReason("add permissions to an account")}
          >
            <button
              type="button"
              aria-label={`Enable ${label.toLowerCase()} for ${name}`}
              disabled={isBusy || disabledCapabilities?.[id]}
              onClick={() => onEnable(id)}
              className={cn(
                PILL,
                PILL_BUTTON,
                "border-dashed border-neutral-400 bg-transparent text-neutral-700 hover:border-neutral-600 hover:bg-neutral-100 dark:border-slate-600 dark:text-slate-300 dark:hover:border-slate-400 dark:hover:bg-slate-800/60 dark:hover:text-slate-100",
              )}
            >
              {pendingAction === id ? (
                <ReloadIcon className="size-3 animate-spin" />
              ) : (
                <PlusIcon className="size-3" />
              )}
              {label}
            </button>
          </AdminOnlyTooltip>
        );
      })}
    </>
  );
}

type OrganizeControlProps = {
  allowed: boolean;
  busy: boolean;
  pending: boolean;
  onEnable: () => void;
};

function GmailOrganizeControl({
  credential,
  ...props
}: OrganizeControlProps & { credential: GoogleOAuthCredential }) {
  if (!credential.gmail_organize_available) return null;
  const granted = hasGoogleOAuthCredentialScopes(credential, [
    GOOGLE_GMAIL_MODIFY_SCOPE,
  ]);
  if (!granted && isColleaguesGoogleAccount(credential)) return null;
  if (!granted && !credential.gmail_organize_upgrade_ready) {
    return (
      <span className="text-xs text-muted-foreground">
        Connect a new Gmail account, then enable email organization.
      </span>
    );
  }
  return (
    <OrganizeEmailControl
      {...props}
      granted={granted}
      name={credential.credential_name}
    />
  );
}

function OrganizeEmailControl({
  allowed,
  busy,
  pending,
  onEnable,
  granted,
  name,
}: OrganizeControlProps & { granted: boolean; name: string }) {
  if (granted) {
    return (
      <span className={cn(PILL, PILL_GRANTED)}>
        <CheckIcon className="size-3" />
        Organize email
      </span>
    );
  }
  return (
    <AdminOnlyTooltip
      allowed={allowed}
      reason={adminOnlyReason("add permissions to an account")}
    >
      <Button
        type="button"
        variant="outline"
        size="sm"
        aria-label={`Enable email organization for ${name}`}
        disabled={!allowed || busy}
        onClick={onEnable}
      >
        {pending ? "Connecting..." : "Enable email organization"}
      </Button>
    </AdminOnlyTooltip>
  );
}

type CheckboxesProps = {
  value: Record<GmailCapability, boolean>;
  onChange: (value: Record<GmailCapability, boolean>) => void;
  onlyRead?: boolean;
};

function GmailCapabilityCheckboxes({
  value,
  onChange,
  onlyRead = false,
}: CheckboxesProps) {
  const idPrefix = useId();

  return (
    <fieldset className="space-y-2">
      <legend className="mb-2 text-sm font-medium">
        What can Skyvern do with this account?
      </legend>
      {CAPABILITIES.filter(({ id }) => !onlyRead || id === "read").map(
        ({ id, label, description }) => (
          <Label
            key={id}
            htmlFor={`${idPrefix}-${id}`}
            className="flex cursor-pointer items-start gap-2.5 rounded-md border px-3 py-2.5 font-normal leading-normal"
          >
            <Checkbox
              id={`${idPrefix}-${id}`}
              className="mt-0.5"
              checked={value[id]}
              onCheckedChange={(checked) =>
                onChange({ ...value, [id]: checked === true })
              }
            />
            <span>
              <span className="block text-sm font-medium">{label}</span>
              <span className="block text-xs text-muted-foreground">
                {description}
              </span>
            </span>
          </Label>
        ),
      )}
      {!onlyRead ? (
        <p className="text-xs text-muted-foreground">
          Google asks you to approve only what you tick. You can enable the
          other one later.
        </p>
      ) : null}
    </fieldset>
  );
}

export {
  GmailCapabilityCheckboxes,
  GmailCapabilityPills,
  GmailOrganizeControl,
  OrganizeEmailControl,
};
