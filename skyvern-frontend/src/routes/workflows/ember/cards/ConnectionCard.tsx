import { useToast } from "@/components/ui/use-toast";
import { useConnectedAccountStore } from "@/components/google-account/connectedAccountStore";
import { PickerIdentity } from "@/components/google-account/AccountIdentity";
import { useEffect, useRef, useState } from "react";
import { usePostHog } from "posthog-js/react";

import type {
  GoogleOAuthCredential,
  MicrosoftOAuthCredential,
} from "@/api/types";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { SharedMailboxPermissionDialog } from "@/components/SharedMailboxPermissionDialog";
import { useMicrosoftConnectInPlace } from "@/hooks/useMicrosoftConnectInPlace";
import { useMicrosoftReconnectPolicy } from "@/hooks/useMicrosoftReconnectPolicy";
import {
  googleReconnectToast,
  hasGoogleOAuthCredentialScopes,
  isGoogleOAuthCredentialActive,
  useGoogleOAuthCredentials,
} from "@/hooks/useGoogleOAuthCredentials";
import { useConnectOnWebsite } from "@/hooks/useConnectOnWebsite";
import {
  hasMicrosoftOAuthCredentialScopes,
  isMicrosoftOAuthCredentialActive,
  MICROSOFT_MAIL_REQUIRED_SCOPES,
  useMicrosoftOAuthCredentials,
} from "@/hooks/useMicrosoftOAuthCredentials";
import {
  buildGoogleOAuthRedirectUri,
  getGoogleOAuthAppOrigin,
  storeGoogleOAuthIntegrationIdForState,
} from "@/routes/integrations/googleOAuth";
import { markGoogleOAuthPopup } from "@/routes/integrations/googleOAuthPopup";
import { useCurrentOrgId } from "@/hooks/useCurrentOrgId";
import { stripBidiIsolates } from "@/util/bidiText";
import { useHasCapability } from "@/store/PageSlots";
import { parseServerStamp } from "@/util/utils";

import {
  connectionCardKey,
  type ConnectionCard as ConnectionCardData,
} from "../narrativeState";
import type { ConnectedAccountChoice } from "../emberTypes";
import { ConnectedAccountChoiceCard } from "./ConnectedAccountChoiceCard";
import {
  type GoogleConnectionAttempt,
  googleConnectionOutcome,
} from "./googleConnectionOutcome";

const POPUP_POLL_MS = 500;
const RELOAD_RETRY_MS = 2000;

const ATTEMPT_STATES = [
  "idle",
  "open",
  "not_completed",
  "partial",
  "popup_blocked",
  "forbidden",
  "start_failed",
] as const;

type AttemptState = (typeof ATTEMPT_STATES)[number];

// The partial row stays the reconnect target until a later attempt settles, so it rides along with every state.
type Outcome = { attempt: AttemptState; partialConnectionId?: string };

const IDLE: Outcome = { attempt: "idle" };

const OUTCOME_STORAGE_PREFIX = "skyvern-ember-connection-outcome:";

// A reload loses the popup, so an open attempt comes back idle; settled outcomes come back as they were.
function readOutcome(storageKey: string | null): Outcome {
  if (!storageKey) return IDLE;
  try {
    const stored = JSON.parse(sessionStorage.getItem(storageKey) ?? "null");
    const attempt = ATTEMPT_STATES.find((state) => state === stored?.attempt);
    if (!attempt) return IDLE;
    return {
      attempt: attempt === "open" ? "idle" : attempt,
      ...(typeof stored.partialConnectionId === "string"
        ? { partialConnectionId: stored.partialConnectionId }
        : {}),
    };
  } catch {
    return IDLE;
  }
}

function writeOutcome(storageKey: string | null, outcome: Outcome) {
  if (!storageKey) return;
  try {
    if (outcome.attempt === "idle" && !outcome.partialConnectionId) {
      sessionStorage.removeItem(storageKey);
    } else {
      sessionStorage.setItem(storageKey, JSON.stringify(outcome));
    }
  } catch {
    // Storage can be unavailable; the outcome then lasts until a reload.
  }
}

const ATTEMPT_FAILURES: Partial<Record<AttemptState, string>> = {
  not_completed: "The connection was not completed.",
  popup_blocked:
    "Your browser blocked the sign-in window. Allow pop-ups for this site, then try again.",
  forbidden: "Organization admin access is required to connect an account.",
  start_failed: "Could not start the connection.",
};

function responseStatus(error: unknown): number | undefined {
  return (error as { response?: { status?: number } } | null)?.response?.status;
}

function OutlookWriteConnect({
  label,
  upgrades,
  scopeProfile,
  permission,
  canAuthorize,
  signIn: { connect, waiting, confirmation },
  onStart,
}: {
  label: string;
  upgrades: MicrosoftOAuthCredential[];
  scopeProfile: string;
  permission: string;
  canAuthorize: boolean;
  signIn: ReturnType<typeof useMicrosoftConnectInPlace>;
  onStart: () => void;
}) {
  const upgradeLabel = `Enable ${permission}`;
  const start = (credential?: MicrosoftOAuthCredential) => {
    onStart();
    void connect(credential, scopeProfile);
  };
  const title = canAuthorize
    ? undefined
    : "Organization admin access is required.";
  return (
    <>
      {upgrades.map((credential) => (
        <div
          key={credential.id}
          data-private
          className="ph-no-capture mt-2 flex items-center justify-between gap-2 text-xs text-muted-foreground"
        >
          <span className="min-w-0 truncate">
            {scopeProfile === "outlook_mail_send" &&
            !hasMicrosoftOAuthCredentialScopes(credential, ["Mail.ReadWrite"])
              ? "Read only: "
              : null}
            <bdi>{stripBidiIsolates(credential.credential_name)}</bdi>
            {credential.email_address ? ` (${credential.email_address})` : ""}
          </span>
          <button
            type="button"
            className="shrink-0 underline underline-offset-2 hover:text-foreground disabled:opacity-60"
            aria-label={`${upgradeLabel} for ${credential.credential_name}${credential.email_address ? ` (${credential.email_address})` : ""}`}
            disabled={!canAuthorize || waiting}
            title={title}
            onClick={() => start(credential)}
          >
            {upgradeLabel}
          </button>
        </div>
      ))}
      <button
        type="button"
        className="mt-3 rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-60"
        disabled={!canAuthorize || waiting}
        title={title}
        onClick={() => start()}
      >
        {!canAuthorize
          ? "Admin required"
          : waiting
            ? "Waiting for sign-in…"
            : label}
      </button>
      <SharedMailboxPermissionDialog {...confirmation} />
    </>
  );
}

type ConnectionCardProps = {
  card: ConnectionCardData;
  turnId?: string | null;
  // Server time the card's turn was posted. An account created after it shows as Connected, whoever made it (a send
  // card lists only the user's own), but is sent as the pick only when it is this card's own attempt.
  postedAt?: string | null;
  selectedConnectionId?: string | null;
  disabled?: boolean;
  onSelect?: (connectionId: string) => void;
  // The account the card shows as picked, so the pick's receipt can name it.
  onSelectionShown?: (choice: ConnectedAccountChoice) => void;
};

type OutlookWriteSignIn = ReturnType<typeof useMicrosoftConnectInPlace> & {
  noIdentity: ReadonlySet<string>;
  pickRef: { current: (connectionId: string) => void };
};

// The sign-in listener sits above ConnectionCardBody because the new account can reach the card's list, turning it to
// Connected and removing the Connect button, before the listener has verified the account and sent it as the pick.
function OutlookWriteCard(props: ConnectionCardProps) {
  const pickRef = useRef<(connectionId: string) => void>(() => {});
  const [noIdentity, setNoIdentity] = useState<ReadonlySet<string>>(new Set());
  const signIn = useMicrosoftConnectInPlace(
    (connectionId, credential) => {
      if (
        hasMicrosoftOAuthCredentialScopes(credential, props.card.requiredScopes)
      ) {
        pickRef.current(connectionId);
      }
    },
    (id) => setNoIdentity((previous) => new Set(previous).add(id)),
  );
  return (
    <ConnectionCardBody
      {...props}
      outlookWriteSignIn={{ ...signIn, noIdentity, pickRef }}
    />
  );
}

export function ConnectionCard(props: ConnectionCardProps) {
  if (
    props.card.scopeProfile === "outlook_mail_send" ||
    props.card.scopeProfile === "outlook_mail_organize" ||
    props.card.scopeProfile === "outlook_mail_send_organize"
  ) {
    return <OutlookWriteCard {...props} />;
  }
  return <ConnectionCardBody {...props} />;
}

function ConnectionCardBody({
  card,
  turnId = null,
  postedAt = null,
  selectedConnectionId = null,
  disabled = false,
  onSelect,
  onSelectionShown,
  outlookWriteSignIn,
}: ConnectionCardProps & {
  outlookWriteSignIn?: OutlookWriteSignIn;
}) {
  const postHog = usePostHog();
  const orgId = useCurrentOrgId();
  const { toast } = useToast();
  const isGoogle = card.provider === "google";
  const accountKind = isGoogle ? "Google" : card.integrationName;
  const google = useGoogleOAuthCredentials({
    enabled: isGoogle,
    includeEmail: true,
    refetchOnMount: "always",
    signInWindow: true,
  });
  const outlookBoth = card.scopeProfile === "outlook_mail_send_organize";
  const outlookOrganize =
    card.scopeProfile === "outlook_mail_organize" || outlookBoth;
  const outlookPermission = outlookBoth
    ? "sending and email organization"
    : outlookOrganize
      ? "email organization"
      : "sending";
  const microsoft = useMicrosoftOAuthCredentials({
    enabled: !isGoogle,
    includeEmail: true,
    outlookOrganizeOnly: outlookOrganize,
  });
  const reconnectPolicy = useMicrosoftReconnectPolicy();
  const canGoogleAuthorize = useHasCapability("google_oauth.authorize");
  const canMicrosoftAuthorize = useHasCapability("microsoft_oauth.authorize");
  const canAuthorize = isGoogle ? canGoogleAuthorize : canMicrosoftAuthorize;
  const [isStarting, setIsStarting] = useState(false);
  const [confirmSetAccount, setConfirmSetAccount] = useState(false);
  const outcomeKey = turnId
    ? `${OUTCOME_STORAGE_PREFIX}${turnId}:${connectionCardKey(card)}`
    : null;
  const [outcome, setOutcomeState] = useState<Outcome>(() =>
    readOutcome(outcomeKey),
  );
  const settle = (next: Outcome) => {
    setOutcomeState(next);
    writeOutcome(outcomeKey, next);
  };
  const settleRef = useRef(settle);
  settleRef.current = settle;
  // An account this card's own sign-in brought in is the user's pick, sent as one at once so the chat stores it.
  // A pick that arrives while the card is disabled is dropped and the picker asks instead; an account is sent at
  // most once per card.
  const pickedIdRef = useRef<string | null>(null);
  const ownPickRef = useRef<(connectionId: string) => void>(() => {});
  const pickRef = outlookWriteSignIn?.pickRef ?? ownPickRef;
  pickRef.current = (connectionId: string) => {
    if (disabled || !onSelect || pickedIdRef.current === connectionId) return;
    pickedIdRef.current = connectionId;
    onSelect(connectionId);
  };
  const selectManually = (connectionId: string) => {
    pickedIdRef.current = connectionId;
    onSelect?.(connectionId);
  };
  const { attempt, partialConnectionId } = outcome;
  const popupRef = useRef<Window | null>(null);
  const snapshotRef = useRef<GoogleOAuthCredential[]>([]);
  const attemptRef = useRef<GoogleConnectionAttempt | null>(null);
  const refetchGoogle = google.refetchCredentials;
  const targetConnectionId =
    card.reconnectConnectionId ?? partialConnectionId ?? null;
  const requiredScopesKey = card.requiredScopes.join(" ");
  const postedMs = postedAt ? parseServerStamp(postedAt) : Number.NaN;
  const newIds = new Set(
    (isGoogle ? google.credentials : microsoft.credentials)
      .filter(
        (credential) => parseServerStamp(credential.created_at) > postedMs,
      )
      .map((credential) => credential.id),
  );

  useEffect(() => {
    if (attempt !== "open") return;
    let cancelled = false;
    let timer = 0;
    let cancelRefetch = true;
    const checkLater = (delay: number) => {
      timer = window.setTimeout(() => void check(), delay);
    };
    const check = async (): Promise<void> => {
      if (!popupRef.current?.closed) return checkLater(POPUP_POLL_MS);
      const { data, isError, fetchStatus } = await refetchGoogle({
        cancelRefetch,
      });
      if (cancelled) return;
      // The next try joins a running load, so that several cards do not stop each other's. A pause gets a new load,
      // because one that was stopped can leave it behind for good.
      cancelRefetch = fetchStatus === "paused";
      // Changes in other tabs replaced this load twice, so this is still the old list.
      if (fetchStatus !== "idle") return checkLater(POPUP_POLL_MS);
      if (isError) return checkLater(RELOAD_RETRY_MS);
      // Such a change stopped the first load, and the next one has not begun.
      if (!data) return checkLater(POPUP_POLL_MS);
      popupRef.current = null;
      const result = googleConnectionOutcome(
        snapshotRef.current,
        data.credentials,
        attemptRef.current,
        requiredScopesKey.split(" ").filter(Boolean),
      );
      if ("connectionId" in result) {
        if (attemptRef.current?.reconnect) toast(googleReconnectToast);
        else useConnectedAccountStore.getState().open(result.connectionId);
      }
      if (result.kind === "connected") pickRef.current(result.connectionId);
      settleRef.current(
        result.kind === "connected" || result.kind === "unattributed"
          ? IDLE
          : result.kind === "partial"
            ? {
                attempt: "partial",
                partialConnectionId: result.connectionId,
              }
            : { attempt: "not_completed", partialConnectionId },
      );
    };
    checkLater(POPUP_POLL_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [
    attempt,
    refetchGoogle,
    partialConnectionId,
    requiredScopesKey,
    pickRef,
    toast,
  ]);

  const choices: ConnectedAccountChoice[] = isGoogle
    ? google.credentials
        .filter(
          (credential) =>
            isGoogleOAuthCredentialActive(credential) &&
            hasGoogleOAuthCredentialScopes(credential, card.requiredScopes),
        )
        .map((credential) => ({
          connection_id: credential.id,
          name: credential.credential_name,
          state: "active",
          email_address: credential.email_address ?? null,
        }))
    : microsoft.credentials
        .filter(
          (credential) =>
            isMicrosoftOAuthCredentialActive(credential) &&
            hasMicrosoftOAuthCredentialScopes(credential, card.requiredScopes),
        )
        .map((credential) => ({
          connection_id: credential.id,
          name: credential.credential_name,
          state: "active",
          email_address: credential.email_address ?? null,
        }));
  const outlookUpgrades = outlookWriteSignIn
    ? microsoft.credentials.filter(
        (credential) =>
          !outlookWriteSignIn.noIdentity.has(credential.id) &&
          ["allowed", "confirm"].includes(
            reconnectPolicy(credential, card.scopeProfile ?? "outlook_mail"),
          ) &&
          isMicrosoftOAuthCredentialActive(credential) &&
          hasMicrosoftOAuthCredentialScopes(
            credential,
            MICROSOFT_MAIL_REQUIRED_SCOPES,
          ) &&
          !hasMicrosoftOAuthCredentialScopes(credential, card.requiredScopes),
      )
    : [];
  // The same connect events the Integrations page sends; the card has no naming step, so a start is also the submit.
  const captureConnectStarted = () => {
    postHog?.capture("integrations.connect_clicked", {
      integration_id: card.integrationId,
      integration_name: card.integrationName,
      surface: "copilot",
    });
    postHog?.capture(`integrations.${card.provider}.connect.started`, {
      org_id: orgId,
      surface: "copilot",
    });
    postHog?.capture("integrations.connect_submitted", {
      integration_id: card.integrationId,
      surface: "copilot",
    });
  };

  const connectOnWebsite = useConnectOnWebsite();
  const targetCredential = google.credentials.find(
    (credential) => credential.id === targetConnectionId,
  );

  const startGoogle = async (setAccount = false) => {
    if (!setAccount && targetCredential?.account_recorded === false) {
      setConfirmSetAccount(true);
      return;
    }
    captureConnectStarted();
    if (connectOnWebsite("Google")) return;
    snapshotRef.current = google.credentials;
    attemptRef.current = null;
    // One named window per card, so starting a sibling card's consent cannot take over this card's popup.
    const authTab = window.open(
      "",
      `skyvern-oauth-${connectionCardKey(card)}`,
      "popup,width=600,height=760",
    );
    if (!authTab) {
      settle({ attempt: "popup_blocked", partialConnectionId });
      return;
    }
    markGoogleOAuthPopup(authTab);
    authTab.opener = null;
    popupRef.current = null;
    settle({ attempt: "idle", partialConnectionId });
    setIsStarting(true);
    try {
      const response = await google.startAuthorize({
        redirect_uri: buildGoogleOAuthRedirectUri(),
        app_origin: getGoogleOAuthAppOrigin(),
        ...(targetConnectionId ? { credential_id: targetConnectionId } : {}),
        scope_profile: card.scopeProfile ?? undefined,
        ...(setAccount ? { set_account: true } : {}),
      });
      attemptRef.current = response.credential_id
        ? {
            credentialId: response.credential_id,
            reconnect: Boolean(targetConnectionId),
          }
        : null;
      storeGoogleOAuthIntegrationIdForState(response.state, card.integrationId);
      storeGoogleOAuthIntegrationIdForState(
        response.state,
        card.integrationId,
        authTab,
      );
      authTab.location.assign(response.authorize_url);
      popupRef.current = authTab;
      settle({ attempt: "open", partialConnectionId });
    } catch (startError) {
      authTab.close();
      // The partly granted account was deleted or can no longer be reauthorized, so the card offers a fresh connect.
      if (
        responseStatus(startError) === 404 &&
        partialConnectionId &&
        !card.reconnectConnectionId
      ) {
        settle(IDLE);
        return;
      }
      settle({
        attempt:
          responseStatus(startError) === 403 ? "forbidden" : "start_failed",
        partialConnectionId,
      });
    } finally {
      setIsStarting(false);
    }
  };

  // Read back from the credential rows rather than this card's attempt, so the outcome survives a reload.
  const connected = card.reconnectConnectionId
    ? choices.find(
        (choice) => choice.connection_id === card.reconnectConnectionId,
      )
    : (choices.find(
        (choice) => choice.connection_id === selectedConnectionId,
      ) ?? choices.find((choice) => newIds.has(choice.connection_id)));
  // Google shows an administrator block on its own page and never returns to the callback, so a popup closed
  // with nothing changed carries no cause and the card does not guess one.
  const failure =
    attempt === "partial"
      ? `${targetCredential?.credential_name ?? "The account"} was connected without the ${card.integrationName} permission. Reconnect it and leave every permission checked.`
      : ATTEMPT_FAILURES[attempt];
  const actionLabel = targetConnectionId ? "Reconnect" : "Connect";
  const shown = choices.find(
    (choice) => choice.connection_id === selectedConnectionId,
  );
  const shownId = shown?.connection_id;
  const shownName = shown?.name;
  const shownEmail = shown?.email_address ?? null;
  useEffect(() => {
    if (shownId && shownName !== undefined) {
      onSelectionShown?.({
        connection_id: shownId,
        name: shownName,
        state: "active",
        email_address: shownEmail,
      });
    }
  }, [shownId, shownName, shownEmail, onSelectionShown]);

  if (connected) {
    return (
      <div className="space-y-2">
        <div className="rounded-lg border border-success/40 bg-success/10 p-3 text-sm">
          <div className="font-medium">Connected</div>
          <div className="mt-1 text-xs text-muted-foreground">
            <PickerIdentity
              account={{
                credential_name: connected.name,
                email_address: connected.email_address,
              }}
              google={
                isGoogle
                  ? google.credentials.find(
                      (item) => item.id === connected.connection_id,
                    )
                  : undefined
              }
            />
          </div>
        </div>
        {choices.length === 1 &&
        choices[0]?.connection_id === selectedConnectionId ? null : (
          <ConnectedAccountChoiceCard
            choices={choices}
            googleAccounts={isGoogle ? google.credentials : undefined}
            accountKind={accountKind}
            selectedConnectionId={selectedConnectionId}
            disabled={disabled || !onSelect}
            onSelect={selectManually}
          />
        )}
      </div>
    );
  }

  return (
    <div className="space-y-2">
      <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-sm">
        <div className="font-medium">
          {actionLabel} {card.integrationName}
        </div>
        <div className="mt-1 text-xs text-muted-foreground">
          {choices.length > 0
            ? `Choose an account below, or connect another one for ${card.integrationName}.`
            : outlookUpgrades.length > 0
              ? `Enable ${outlookPermission} on an account below, or connect another one for ${card.integrationName}.`
              : targetConnectionId
                ? `Reconnect this account so it can use ${card.integrationName}.`
                : `Connect an account to use ${card.integrationName}.`}
        </div>
        {failure ? (
          <div role="alert" className="mt-2 text-xs text-destructive">
            {failure}
          </div>
        ) : null}
        {isGoogle && attempt === "not_completed" ? (
          <button
            type="button"
            className="mt-2 text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground disabled:opacity-60"
            disabled={isStarting || !canAuthorize}
            onClick={() => void startGoogle()}
          >
            Try again
          </button>
        ) : isGoogle ? (
          <button
            type="button"
            className="mt-3 rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-60"
            disabled={
              isStarting ||
              !canAuthorize ||
              (Boolean(targetConnectionId) && google.isLoading)
            }
            title={
              canAuthorize
                ? undefined
                : "Organization admin access is required."
            }
            onClick={() => void startGoogle()}
          >
            {isStarting
              ? "Opening…"
              : !canAuthorize
                ? "Admin required"
                : attempt === "open"
                  ? "Waiting for sign-in…"
                  : failure && attempt !== "partial"
                    ? `${actionLabel} again`
                    : actionLabel}
          </button>
        ) : outlookWriteSignIn && card.scopeProfile ? (
          <OutlookWriteConnect
            label={actionLabel}
            upgrades={outlookUpgrades}
            scopeProfile={card.scopeProfile}
            permission={outlookPermission}
            canAuthorize={canAuthorize}
            signIn={outlookWriteSignIn}
            onStart={captureConnectStarted}
          />
        ) : (
          <a
            className="mt-3 inline-block rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
            href="/integrations"
            target="_blank"
            rel="noreferrer"
          >
            {canAuthorize ? actionLabel : "Admin required"} on the Integrations
            page
          </a>
        )}
      </div>
      <ConfirmDialog
        open={confirmSetAccount}
        onOpenChange={setConfirmSetAccount}
        title="Set Google account?"
        description="This connection has no recorded Google account. Sign in with the account it should use. Workflows using this connection will use that account."
        reversible
        confirmLabel="Continue"
        confirmVariant="default"
        onConfirm={() => {
          setConfirmSetAccount(false);
          void startGoogle(true);
        }}
      />
      {choices.length > 0 ? (
        <ConnectedAccountChoiceCard
          choices={choices}
          googleAccounts={isGoogle ? google.credentials : undefined}
          accountKind={accountKind}
          selectedConnectionId={selectedConnectionId}
          disabled={disabled || !onSelect}
          onSelect={selectManually}
        />
      ) : null}
    </div>
  );
}
