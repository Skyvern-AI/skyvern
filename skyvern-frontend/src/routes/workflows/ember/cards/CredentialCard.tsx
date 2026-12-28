import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { ChevronDownIcon, LockClosedIcon } from "@radix-ui/react-icons";
import { useDebounce } from "use-debounce";

import { getClient } from "@/api/AxiosClient";
import { isPasswordCredential, type CredentialApiResponse } from "@/api/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import {
  isCredentialNotFoundError,
  useCredentialQuery,
} from "@/routes/workflows/hooks/useCredentialQuery";

import {
  AppliedCheck,
  CardBody,
  CardFooter,
  CardHeader,
  EmberCard,
  GutterRow,
} from "./cardChrome";
import {
  AttentionMarker,
  AttentionTray,
  type AttentionTrayPresentation,
} from "./AttentionTray";
import { TURN_ROW_INSET } from "./cardLayout";
import type {
  CredentialBinding,
  CredentialSiteAnswer,
  CredentialSiteQuestion,
  ManagedAddressSetup,
} from "../emberTypes";
import { useDemoLoginGuide } from "@/hooks/useDemoLoginGuide";

// Union of the request-policy reason tokens and the run-derived pause reasons. `type`/`reason` are the
// only fields a minimal signal guarantees; the rest is populated only by a timed pause signal.
export type CredentialRequiredReason =
  | "workflow_credential_inputs_unbound"
  | "credential_name_unresolved"
  | "credential_invention_requested"
  | "raw_secret"
  | "credential_deferred_draft"
  | "assistant_directed"
  | "missing_credential_run_failure"
  | "credential_missing_totp"
  | "credential_rejected_by_site"
  | "credential_email_setup"
  | "credential_registration";

// What Generate and save would store. Never carries a password; the server generates it.
export interface CredentialRegistrationDetails {
  username: string;
  credential_name: string;
  attempted?: boolean;
  outcome?: "rejected" | "unknown" | "created_not_connected" | null;
}

export interface CredentialRequiredFrame {
  type: "credential_required";
  reason: CredentialRequiredReason;
  turn_id?: string;
  workflow_copilot_chat_id?: string;
  ember_chat_id?: string;
  // Dynamic ask text; only a richer, timed signal supplies one today.
  message?: string;
  login_page_urls?: string[];
  credential_refs?: string[];
  suggested_credential_usage?: Record<string, number>;
  // Set by the server only when the user named exactly one login this turn.
  named_credential_id?: string | null;
  timeout_seconds?: number;
  expires_at?: string;
  signing_in?: boolean;
  credential_binding?: CredentialBinding | null;
  registration?: CredentialRegistrationDetails | null;
  site_question?: CredentialSiteQuestion | null;
  one_time_code_offer?: boolean;
  one_time_code_origin?: string | null;
  timestamp?: string;
}

export type CredentialCardMode = "terminal" | "inline-pause" | "auto-bound";

export type CredentialPauseOutcome =
  | "connected"
  | "skipped"
  | "timeout"
  | "signed_in"
  | "not_admitted"
  | "user_message"
  | "code_submitted";

export interface CredentialPauseHistorical {
  outcome: CredentialPauseOutcome;
  credentialId?: string;
  // Captured at connect time so the receipt names the credential without a lookup.
  name?: string;
  // The answer to the site question, with the origins it was asked about, so a reload shows both.
  siteAnswer?: CredentialSiteAnswer;
  siteA?: string;
  // Every site the login was saved for when asked; siteA is the first.
  savedSites?: string[];
  siteB?: string;
  // The site was saved on the login after the request ended, so it was not connected.
  siteSavedNotConnected?: boolean;
}

// A picker row: id/name plus a secondary discriminator (the login username) so two credentials
// saved under the same name stay distinguishable.
interface PickerCredential {
  credentialId: string;
  name: string;
  secondary?: string;
}

function toPickerCredential(
  credential: CredentialApiResponse,
): PickerCredential {
  return {
    credentialId: credential.credential_id,
    name: credential.name,
    secondary:
      credential.credential && isPasswordCredential(credential.credential)
        ? credential.credential.username
        : undefined,
  };
}

type OrgCredentialList =
  | { status: "loading" }
  | { status: "error" }
  // forSearch is the term these rows answer, so the picker can tell whether they still answer the
  // one in the box. Offering rows fetched for an earlier term lets Enter submit an unrelated login.
  | { status: "ready"; credentials: PickerCredential[]; forSearch: string };

export interface CredentialCardProps {
  frame: CredentialRequiredFrame;
  mode: CredentialCardMode;
  resolvedOutcome?: CredentialPauseHistorical;
  // undefined = primary CTA (wiring opens the add-credential modal); a string
  // id = the user picked an already-stored credential. name rides along so the
  // receipt shows it and the resume/continue references it without a lookup.
  onConnect: (credentialId?: string, name?: string) => void;
  onSkip: () => void;
  // Opens the credential editor on the saved record an update ask names.
  onUpdateCredential?: (credential: CredentialApiResponse) => void;
  // Email-setup cards only: reads the named login's setup without answering the ask.
  onCheckEmailSetup?: () => Promise<ManagedAddressSetup>;
  // Terminal connect auto-sends a "continue" turn; the receipt says so instead
  // of the plain "added". Defaults false so inline-pause and every other caller
  // keep the existing copy.
  continued?: boolean;
  // Bumped by the parent when a credential is created so the one-shot fetch re-runs and the new
  // credential shows up in the picker (e.g. if the resume POST failed and the ask is still live).
  reloadKey?: number;
  // "auto-bound" mode only: the credential the turn silently bound, named in the receipt.
  autoBound?: { credentialId: string; name: string };
  // "auto-bound" mode only: whether the Change affordance is live (the tail turn). A scrollback
  // receipt stays read-only so a pick can't optimistically resolve without an actual continuation.
  canChange?: boolean;
  // Set when the chat docks this ask above the composer instead of in the transcript.
  tray?: AttentionTrayPresentation;
  // Set when the ask is a step of the inline question card, which draws the frame around it.
  step?: CredentialStepPresentation;
  // Offered only when the card's browser is the one on screen, so the user signs in where the agent looks.
  signIn?: ManualSignInOffer;
  // Offered beside signIn on an update card whose frame bound a code field in that browser.
  oneTimeCode?: OneTimeCodeOffer;
  // Registration cards only: saves a server-generated password under the frame's username and name.
  onGenerate?: () => void;
  offerCredentials?: boolean;
  // Asked after the user picked a login saved for another site; overrides the frame's own copy.
  siteQuestion?: CredentialSiteQuestion | null;
  // Set while a site answer is in flight or its save is being confirmed.
  siteAnswerPending?: boolean;
  onSiteAnswer?: (answer: CredentialSiteAnswer) => void;
  onDismissSiteQuestion?: () => void;
}

export interface CredentialStepContent {
  message?: string;
  title: string;
  countdown: ReactNode;
  lines: ReactNode[];
  actions: ReactNode;
  dismiss: Omit<AskDismiss, "node"> | null;
}

export interface CredentialStepPresentation {
  render: (content: CredentialStepContent) => ReactNode;
}

// The control that leaves an ask unanswered. The tray and card draw `node`; a step draws its own button.
interface AskDismiss {
  label: string;
  ariaLabel?: string;
  onClick: () => void;
  disabled: boolean;
  node: ReactNode;
}

export interface ManualSignInOffer {
  busy: boolean;
  // Set after a Done that found no sign-in cookies for the site.
  notFoundHost?: string;
  // Set after a Done whose sign-in could not be read or saved.
  saveFailed?: boolean;
  onStart: () => void;
  onDone: () => void;
}

export interface OneTimeCodeOffer {
  busy: boolean;
  // Set after an entry that did not sign in; the card then offers signing in yourself only.
  failed?: "not_accepted" | "expired" | "unavailable" | "unknown";
  onSubmit: (code: string) => Promise<void>;
}

const ONE_TIME_CODE_FAILURE_LINE: Record<
  NonNullable<OneTimeCodeOffer["failed"]>,
  string
> = {
  not_accepted:
    "The page was still asking for a code after yours was typed, so it was cleared. Check the browser, or sign in yourself.",
  expired:
    "The page changed before the code was entered, so it was not used. Sign in yourself instead.",
  unavailable:
    "Skyvern could not enter the code, so it was not used. Sign in yourself instead.",
  unknown:
    "Skyvern could not confirm whether the code was used. Check the browser, or sign in yourself.",
};

const URL_MATCHED_UPDATE_WHY_LINE =
  "Ember chose this saved login because its saved URL matches this page. Updating it changes it everywhere it is used.";
const SIGN_IN_WHY_LINE =
  "So it can sign in on your behalf when this workflow runs — stored encrypted, never shown in chat.";

// Exported for reuse elsewhere instead of re-deriving reason copy.
// eslint-disable-next-line react-refresh/only-export-components
export const CREDENTIAL_WHY_LINE_BY_REASON: Record<
  CredentialRequiredReason,
  string
> = {
  workflow_credential_inputs_unbound: SIGN_IN_WHY_LINE,
  // Neutral reason when no more specific typed cause applies; older stored chats also carry it.
  assistant_directed: SIGN_IN_WHY_LINE,
  credential_name_unresolved:
    "I couldn't tell which saved credential you meant — connect or pick the right one so the workflow can sign in.",
  credential_invention_requested:
    "I can't invent login details — connect a real credential so the workflow can sign in safely.",
  raw_secret:
    "Don't paste secrets directly in chat — connect a credential so it's stored encrypted instead.",
  missing_credential_run_failure:
    "The last run stopped here because no credential was available — connect one so it can sign in automatically next time.",
  credential_deferred_draft:
    "You held off on this earlier — connect a credential now so the workflow can sign in when it runs.",
  credential_missing_totp:
    "This saved login has no 2FA method, so the workflow can't pass the verification step. Add one in the credential editor — codes never go through chat.",
  credential_rejected_by_site:
    "Update the saved password or one-time code here and I'll try the sign-in again.",
  credential_email_setup:
    "Skyvern can receive this login's verification codes at an email address made for it. Codes never go through chat.",
  credential_registration:
    "Generate and save creates a strong password and stores it in your credentials — it never appears in chat. Saving it does not create the account; I'll still submit the sign-up form.",
};

// Mirrors the credentials route: it caps `search` at 200 characters and pages at 100. A longer term
// is rejected outright, leaving a Retry that can never succeed.
const CREDENTIAL_SEARCH_MAX = 200;
const CREDENTIAL_PAGE_SIZE = 100;

// The box itself is capped, not just the term sent to the route: searching a silent prefix of a
// longer visible term offers rows that its hidden characters exclude. Counted in code points, as
// the route's length check is; slicing UTF-16 units can halve an emoji, which Axios cannot encode.
function clampSearch(term: string): string {
  return Array.from(term).slice(0, CREDENTIAL_SEARCH_MAX).join("");
}

// Applied to both the request and every comparison against it — trimming one side only would leave
// forSearch and the live term permanently unequal on a padded query.
function normalizeSearch(term: string): string {
  return term.trim();
}

const LIVE_REGION_SELECTOR =
  '[aria-live]:not([aria-live="off"]), [role="status"], [role="log"], [role="alert"]';
const SEARCH_FAILED_ANNOUNCEMENT = "Couldn't run that search.";

// Title and meta fit the one-line receipt; detail is the full sentence behind its chevron.
const SKIP_OUTCOME = {
  title: "Sign-in skipped",
  meta: "test may stop at login",
  detail: "Credential setup skipped — test run may stop at the login step.",
};
const UPDATE_SKIP_OUTCOME = { title: "Credential not updated" };
const BOUND_UPDATE_SKIP_OUTCOME = {
  title: "Credential not updated",
  meta: "keeps its saved sign-in",
  detail: "Credential not updated — the workflow keeps its saved sign-in.",
};
const UNBOUND_UPDATE_SKIP_OUTCOME = {
  title: "Credential not updated",
  meta: "not used by the saved workflow",
  detail: "Credential not updated. The saved workflow does not use it.",
};
const EMAIL_SETUP_SKIP_OUTCOME = {
  title: "Email code setup skipped",
  detail:
    "This login was not chosen on this card. An address you created stays on the login.",
};
const EMAIL_SETUP_TIMEOUT_OUTCOME = {
  ...EMAIL_SETUP_SKIP_OUTCOME,
  title: "Email code setup timed out",
};
const SIGNED_IN_DETAIL =
  "For this test · later runs usually won't stay signed in · no password stored";
const TIMEOUT_OUTCOME = {
  title: "Sign-in request timed out",
  meta: "test may stop at login",
  detail: "Credential request timed out — test run may stop at the login step.",
};

function siteFromLoginPageUrls(urls: string[] | undefined): string {
  const first = urls?.[0];
  if (!first) {
    return "the site";
  }
  try {
    return new URL(first).origin;
  } catch {
    return first;
  }
}

function formatCountdown(remainingMs: number): string {
  const totalSeconds = Math.max(0, Math.ceil(remainingMs / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

// A minute-rounded phrase for the screen-reader announcement: its text only
// changes once a minute, so aria-live fires once a minute, not every second.
// Derives minutes the same way formatCountdown does (floor of whole seconds)
// so the two can never disagree at a minute boundary.
function formatCountdownAnnouncement(remainingMs: number): string {
  const totalSeconds = Math.max(0, Math.ceil(remainingMs / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  if (minutes < 1) {
    return "Less than a minute left to connect";
  }
  return minutes === 1
    ? "1 minute left to connect"
    : `${minutes} minutes left to connect`;
}

// A missing OR malformed expires_at both fail safe as already-expired rather
// than leaving the card permanently enabled with a "NaN:NaN" countdown. This
// intentionally has no separate loading state: entering inline-pause mode
// before expires_at is populated renders "Timed out" rather than a spinner.
function computeRemainingMs(expiresAt: string): number {
  const ms = Date.parse(expiresAt) - Date.now();
  return Number.isNaN(ms) ? 0 : ms;
}

function useCountdown(expiresAt: string, active: boolean) {
  const [remainingMs, setRemainingMs] = useState(() =>
    computeRemainingMs(expiresAt),
  );

  useEffect(() => {
    if (!active) {
      return;
    }
    setRemainingMs(computeRemainingMs(expiresAt));
    const id = setInterval(() => {
      const next = computeRemainingMs(expiresAt);
      setRemainingMs(next);
      // Stop ticking once expired instead of re-rendering every second forever.
      if (next <= 0) {
        clearInterval(id);
      }
    }, 1000);
    return () => clearInterval(id);
  }, [expiresAt, active]);

  return { remainingMs, expired: remainingMs <= 0 };
}

// Every button in a card's action rows is 28px. The secondary fill is ~1.04:1 against the light card, so it
// carries an edge there; dark keeps a transparent border and 1px less padding, so the box does not change.
function compactButtonClass(
  variant?: "default" | "secondary" | "outline" | "link",
) {
  if (variant === "secondary") {
    return "h-7 border border-border px-[7px] dark:border-transparent";
  }
  return variant === "link" ? "h-7" : "h-7 px-2";
}

// Searchable picker over the whole org credential list. Built on the cmdk primitives (same pattern as
// the workflow-builder CredentialCombobox) rather than importing it, since that one pulls react-query
// and the Ember chat's test harness has no QueryClientProvider.
function CredentialPicker({
  credentials,
  suggestedIds,
  suggestedUsage,
  disabled,
  onPick,
  search,
  onSearchChange,
  searchFailed,
  searchPending,
  resultsTruncated,
  onRetrySearch,
  triggerLabel = "Select saved credential",
  triggerVariant = "secondary",
  triggerClassName = `gap-1 ${compactButtonClass(triggerVariant)}`,
  // Popover content matches the trigger width by default; a content-width trigger (e.g. "Change")
  // needs an explicit width here or the dropdown collapses to the label and hides its search/rows.
  contentClassName = "w-[var(--radix-popover-trigger-width)] min-w-[240px]",
}: {
  credentials: PickerCredential[];
  // Ember's suggested candidates for this sign-in (only inline-pause frames carry them; terminal
  // asks deliberately don't stamp payload candidates, so they show a plain list).
  suggestedIds?: string[];
  suggestedUsage?: Record<string, number>;
  disabled?: boolean;
  onPick: (credentialId: string, name: string) => void;
  // The org list is one unpaginated page, so searching it reaches the server and cmdk's own filter
  // is off: it would re-filter a server result on a narrower field set and hide matched rows.
  search: string;
  onSearchChange: (search: string) => void;
  // The rows below are the previous query's result when a search fails, so the list says so instead
  // of letting them stand as the answer.
  searchFailed: boolean;
  // True while the rows on hand answer an earlier term than the one in the box.
  searchPending: boolean;
  // The response filled a whole page, so there may be more matches than are listed.
  resultsTruncated: boolean;
  onRetrySearch: () => void;
  triggerLabel?: string;
  triggerVariant?: "secondary" | "outline";
  triggerClassName?: string;
  contentClassName?: string;
}) {
  const [open, setOpen] = useState(false);
  const suggestedSet = new Set(suggestedIds ?? []);
  const suggested = (suggestedIds ?? []).flatMap((id) =>
    credentials.filter((c) => c.credentialId === id),
  );
  const rest = credentials.filter((c) => !suggestedSet.has(c.credentialId));
  const renderItem = (credential: PickerCredential, agentCount?: number) => (
    <CommandItem
      key={credential.credentialId}
      // cmdk tracks the highlighted row by value, so it carries the id to stay unique per row.
      value={`${credential.name} ${credential.secondary ?? ""} ${credential.credentialId}`}
      onSelect={() => {
        // A pick after the pause expires would submit an already-rejected resume token; the popover
        // closes on `disabled` above, this guards a click already in flight.
        if (disabled) return;
        setOpen(false);
        onPick(credential.credentialId, credential.name);
      }}
    >
      <div className="flex min-w-0 flex-col">
        <span className="truncate">{credential.name}</span>
        {credential.secondary ? (
          <span className="truncate text-[11px] text-muted-foreground">
            {credential.secondary}
          </span>
        ) : null}
        <span className="truncate text-[11px] text-muted-foreground">
          {credential.credentialId}
        </span>
        {agentCount ? (
          <span className="truncate text-[11px] text-muted-foreground">
            Used by {agentCount} of your {agentCount === 1 ? "agent" : "agents"}
          </span>
        ) : null}
      </div>
    </CommandItem>
  );
  return (
    <Popover
      open={open && !disabled}
      onOpenChange={(nextOpen) => {
        setOpen(nextOpen);
        // Closing drops the term, as CredentialCombobox does. A zero-match term left behind keeps
        // the card in search mode, and on the auto-bound receipt that hides its only route to
        // adding a credential.
        if (!nextOpen) {
          onSearchChange("");
        }
      }}
    >
      <PopoverTrigger asChild>
        <Button
          type="button"
          role="combobox"
          aria-expanded={open}
          variant={triggerVariant}
          size="sm"
          disabled={disabled}
          className={triggerClassName}
        >
          <span className="truncate">{triggerLabel}</span>
          <ChevronDownIcon className="size-4 shrink-0 opacity-60" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className={`${contentClassName} p-0`}
        align="start"
        // The chat stops the running turn on any Escape that reaches the window.
        onEscapeKeyDown={(event) => event.stopPropagation()}
      >
        <Command shouldFilter={false}>
          <CommandInput
            placeholder="Search credentials..."
            value={search}
            onValueChange={onSearchChange}
          />
          <CommandList>
            {searchFailed ? (
              <div className="px-2 py-1.5 text-[11px] leading-relaxed text-muted-foreground">
                Couldn&apos;t run that search.{" "}
                <button
                  type="button"
                  onClick={onRetrySearch}
                  className="font-medium text-foreground underline"
                >
                  Retry
                </button>
              </div>
            ) : searchPending ? (
              <div className="px-2 py-1.5 text-[11px] text-muted-foreground">
                Searching…
              </div>
            ) : (
              <CommandEmpty>No credentials found.</CommandEmpty>
            )}
            {resultsTruncated && !searchPending && !searchFailed ? (
              <div className="px-2 py-1.5 text-[11px] leading-relaxed text-muted-foreground">
                Showing the first {CREDENTIAL_PAGE_SIZE}. Narrow the search if
                yours isn&apos;t listed.
              </div>
            ) : null}
            {suggested.length > 0 ? (
              // Ember's suggestion(s) pinned first; cmdk highlights the first item, so one Enter
              // accepts it. The full org list stays below to override.
              <CommandGroup heading="Suggested">
                {suggested.map((credential) =>
                  renderItem(
                    credential,
                    suggestedUsage?.[credential.credentialId],
                  ),
                )}
              </CommandGroup>
            ) : null}
            <CommandGroup
              heading={suggested.length > 0 ? "All credentials" : undefined}
            >
              {rest.map((credential) => renderItem(credential))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

// Read from the page rather than inferred from `mode`: an inline pause restored after a reload
// renders outside the chat's live region, so the mode alone cannot say whether one surrounds us.
function useInsideLiveRegion() {
  const rootRef = useRef<HTMLDivElement>(null);
  const [insideLiveRegion, setInsideLiveRegion] = useState(false);
  useLayoutEffect(() => {
    setInsideLiveRegion(
      Boolean(rootRef.current?.parentElement?.closest(LIVE_REGION_SELECTOR)),
    );
  }, []);
  return [rootRef, insideLiveRegion] as const;
}

function PauseCountdown({
  remainingMs,
  expired,
}: {
  remainingMs: number;
  expired: boolean;
}) {
  return (
    <>
      <span
        aria-hidden="true"
        className="flex-none text-[11px] tabular-nums text-muted-foreground"
      >
        {expired ? "Timed out" : formatCountdown(remainingMs)}
      </span>
      {/* Separate from the visible per-second display: this text only
          changes once a minute, so screen readers aren't spammed. */}
      <span className="sr-only" aria-live="polite">
        {expired ? "Timed out" : formatCountdownAnnouncement(remainingMs)}
      </span>
    </>
  );
}

function skipDismiss(onSkip: () => void, disabled: boolean): AskDismiss {
  return {
    label: "Skip",
    ariaLabel: "Skip for now",
    onClick: () => onSkip(),
    disabled,
    node: (
      <Button
        type="button"
        size="sm"
        variant="secondary"
        className={compactButtonClass("secondary")}
        aria-label="Skip for now"
        onClick={() => onSkip()}
        disabled={disabled}
      >
        Skip
      </Button>
    ),
  };
}

// Reasons whose card asks to fix the one credential the turn already chose.
// eslint-disable-next-line react-refresh/only-export-components
export const UPDATE_ASK_REASONS: readonly string[] = [
  "credential_missing_totp",
  "credential_rejected_by_site",
  "credential_email_setup",
];

const EMAIL_SETUP_REQUIRED_LINE: Record<string, string> = {
  other_code_method:
    "This login already has another code method. In the editor, turn that method off and save, then open the editor again to create a Skyvern address.",
  address_detached:
    "This login no longer uses its earlier Skyvern address. In the editor, enter that address again and save, or revoke it to create a new one.",
  address_revoked:
    "This login's Skyvern address was revoked. You can create a new one in the editor.",
};
const EMAIL_SETUP_UNAVAILABLE_LINE: Record<string, string> = {
  not_offered: "Skyvern addresses aren't available in this workspace.",
  plan: "Skyvern addresses need the Pro plan.",
  role_denied:
    "Your role can't set up Skyvern addresses. Ask a workspace admin.",
  login_not_accessible: "You no longer have access to this login.",
  login_read_only:
    "This login comes from a connected vault, so it can't be edited here.",
  address_disabled:
    "This login's Skyvern address is turned off. Turn it on under Email Forwarding in Settings.",
  address_limit:
    "This workspace has reached its limit of Skyvern addresses. Revoke one you no longer use under Email Forwarding in Settings.",
  check_failed: "Couldn't check this login's Skyvern address.",
};
const CODE_METHOD_LABEL: Record<ManagedAddressSetup["code_method"], string> = {
  authenticator: "authenticator app",
  email: "email",
  text: "text message",
  none: "none",
  unknown: "unknown",
};

function emailSetupLine(setup: ManagedAddressSetup): string {
  if (setup.status === "ready") {
    return "This login gets its codes at a Skyvern address. Open it to copy the address for the site.";
  }
  if (setup.status === "unavailable") {
    return (
      EMAIL_SETUP_UNAVAILABLE_LINE[setup.reason ?? ""] ??
      "A Skyvern address isn't available for this login."
    );
  }
  return (
    EMAIL_SETUP_REQUIRED_LINE[setup.reason ?? ""] ??
    "This login has no Skyvern address yet. You create one in the credential editor."
  );
}

// Setting up happens in the editor and only refreshes this card; "Use this login" is what answers it.
function CredentialEmailSetupAsk({
  frame,
  credentialId,
  reloadKey,
  onCheckEmailSetup,
  onUpdateCredential,
  onConnect,
  onSkip,
  tray,
  step,
  signIn,
}: Omit<Readonly<CredentialCardProps>, "mode"> & { credentialId: string }) {
  const { remainingMs, expired } = useCountdown(frame.expires_at ?? "", true);
  const [rootRef, insideLiveRegion] = useInsideLiveRegion();
  const {
    data: credential,
    isFetching,
    isError,
    refetch,
  } = useCredentialQuery(credentialId, { retry: false });
  const [setup, setSetup] = useState<ManagedAddressSetup | null>(null);
  const [checking, setChecking] = useState(true);
  const [retryKey, setRetryKey] = useState(0);
  const checkRef = useRef(onCheckEmailSetup);
  checkRef.current = onCheckEmailSetup;
  const refreshedKey = useRef(`${reloadKey}:${retryKey}`);
  useEffect(() => {
    let stale = false;
    setChecking(true);
    const key = `${reloadKey}:${retryKey}`;
    if (refreshedKey.current !== key) {
      refreshedKey.current = key;
      void refetch();
    }
    void (async () => {
      let next: ManagedAddressSetup | null = null;
      try {
        next = (await checkRef.current?.()) ?? null;
      } catch (error) {
        // Log only the message: an AxiosError carries the resume token in its request config.
        console.error(
          "Failed to check the email code setup:",
          error instanceof Error ? error.message : String(error),
        );
      }
      if (stale) return;
      setSetup(next);
      setChecking(false);
    })();
    return () => {
      stale = true;
    };
  }, [reloadKey, retryKey, refetch]);

  const site = siteFromLoginPageUrls(frame.login_page_urls);
  const inaccessible = setup?.reason === "login_not_accessible";
  const status = checking
    ? "Checking this login's email code setup…"
    : setup
      ? emailSetupLine(setup)
      : "Couldn't check this login's email code setup.";
  const canRetry =
    !checking && (setup === null || setup.reason === "check_failed" || isError);
  const setupLeads = setup?.status === "setup_required";
  const useButton = (
    <Button
      type="button"
      size="sm"
      variant={setupLeads ? "outline" : "default"}
      className={compactButtonClass()}
      disabled={expired || checking || !setup || inaccessible}
      onClick={() => onConnect(credentialId, credential?.name)}
    >
      Use this login
    </Button>
  );
  const refreshing = checking || isFetching;
  const editorButton =
    setup && !inaccessible && setup.reason !== "login_read_only" ? (
      <Button
        type="button"
        size="sm"
        variant={setupLeads ? "default" : "outline"}
        className={`${compactButtonClass()} aria-disabled:opacity-50`}
        disabled={expired || !credential || !onUpdateCredential}
        // Closing the editor returns focus here during the re-check, and a disabled button can't take it.
        aria-disabled={refreshing}
        onClick={() => {
          if (!refreshing && credential) onUpdateCredential?.(credential);
        }}
      >
        {setup.status === "ready"
          ? "View address"
          : setupLeads
            ? "Set up Skyvern address"
            : "Use another code method"}
      </Button>
    ) : null;
  const countdown = (
    <PauseCountdown remainingMs={remainingMs} expired={expired} />
  );

  if (signIn && frame.signing_in) {
    return (
      <ManualSignInAsk
        frame={frame}
        site={site}
        tray={tray}
        step={step}
        countdown={countdown}
        disabled={expired}
        signIn={signIn}
        onCancel={onSkip}
        alternative={useButton}
      />
    );
  }
  return (
    <AskChrome
      tray={tray}
      step={step}
      rootRef={rootRef}
      message={frame.message}
      title={
        credential
          ? `Set up email codes for '${credential.name}' to sign in to ${site}`
          : `Set up email codes for your saved login to ${site}`
      }
      countdown={countdown}
      lines={[
        <span
          key="why"
          className="text-[11px] leading-relaxed text-muted-foreground"
        >
          {CREDENTIAL_WHY_LINE_BY_REASON[frame.reason]}
        </span>,
        <span key="status" className="text-xs leading-relaxed">
          {status}
        </span>,
        ...(setup
          ? [
              <span
                key="code-method"
                className="text-[11px] leading-relaxed text-muted-foreground"
              >
                {`Code method this login has now: ${CODE_METHOD_LABEL[setup.code_method]}`}
              </span>,
            ]
          : []),
        ...(signIn
          ? [
              <SignInScopeLine
                key="sign-in-scope"
                remedy="use the saved login"
              />,
            ]
          : []),
      ]}
      actions={
        <>
          {editorButton}
          {useButton}
          {canRetry ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              className={compactButtonClass()}
              disabled={expired}
              onClick={() => setRetryKey((key) => key + 1)}
            >
              Retry
            </Button>
          ) : null}
          {signIn ? (
            <SignInMyselfButton signIn={signIn} disabled={expired} />
          ) : null}
        </>
      }
      dismiss={skipDismiss(onSkip, expired)}
      announcer={
        <span
          className="sr-only"
          role={insideLiveRegion ? undefined : "status"}
        >
          {insideLiveRegion ? "" : status}
        </span>
      }
    />
  );
}

// Asks to fix the one credential already in use, so it offers no picker and no way to add another.
function CredentialUpdateAsk({
  frame,
  credentialId,
  onUpdateCredential,
  onSkip,
  tray,
  step,
  signIn,
  oneTimeCode,
}: {
  frame: CredentialRequiredFrame;
  credentialId: string;
  onUpdateCredential?: (credential: CredentialApiResponse) => void;
  onSkip: () => void;
  tray?: AttentionTrayPresentation;
  step?: CredentialStepPresentation;
  signIn?: ManualSignInOffer;
  oneTimeCode?: OneTimeCodeOffer;
}) {
  const { remainingMs, expired } = useCountdown(frame.expires_at ?? "", true);
  const [rootRef, insideLiveRegion] = useInsideLiveRegion();
  const credentialQuery = useCredentialQuery(credentialId, { retry: false });
  const credential = credentialQuery.data;
  const site = siteFromLoginPageUrls(frame.login_page_urls);
  const rejected = frame.reason === "credential_rejected_by_site";
  const notFound =
    credentialQuery.isError && isCredentialNotFoundError(credentialQuery.error);
  const loadFailure = credentialQuery.isError
    ? notFound
      ? "This saved login no longer exists."
      : "Couldn't load this saved login."
    : null;
  const status = credential ? "" : (loadFailure ?? "Loading saved login…");
  const signingIn = Boolean(signIn && frame.signing_in);
  const disabled = expired || Boolean(oneTimeCode?.busy);
  const codeFailure =
    signIn && oneTimeCode?.failed
      ? ONE_TIME_CODE_FAILURE_LINE[oneTimeCode.failed]
      : "";
  const updateButton = (
    <Button
      type="button"
      size="sm"
      variant={signingIn ? "outline" : "default"}
      className={compactButtonClass()}
      disabled={disabled || !credential || !onUpdateCredential}
      onClick={() => credential && onUpdateCredential?.(credential)}
    >
      {rejected ? "Update credential" : "Add 2FA method"}
    </Button>
  );

  if (signIn && signingIn) {
    return (
      <ManualSignInAsk
        frame={frame}
        site={site}
        tray={tray}
        step={step}
        countdown={
          <PauseCountdown remainingMs={remainingMs} expired={expired} />
        }
        disabled={expired}
        signIn={signIn}
        onCancel={onSkip}
        alternative={updateButton}
      />
    );
  }
  return (
    <AskChrome
      tray={tray}
      step={step}
      rootRef={rootRef}
      message={frame.message}
      title={
        rejected
          ? `Update ${credential ? `'${credential.name}'` : "your saved login"} to sign in to ${site}`
          : credential
            ? `Add 2FA to '${credential.name}' to sign in to ${site}`
            : `Add 2FA to your saved login for ${site}`
      }
      countdown={<PauseCountdown remainingMs={remainingMs} expired={expired} />}
      lines={[
        <span
          key="why"
          className="text-[11px] leading-relaxed text-muted-foreground"
        >
          {frame.credential_binding === "matched_by_saved_url"
            ? URL_MATCHED_UPDATE_WHY_LINE
            : CREDENTIAL_WHY_LINE_BY_REASON[frame.reason]}
        </span>,
        ...(signIn
          ? [
              <SignInScopeLine
                key="sign-in-scope"
                remedy="update the saved login"
              />,
            ]
          : []),
        ...(codeFailure
          ? [
              <span
                key="one-time-code-failed"
                className="text-[11px] leading-relaxed text-muted-foreground"
              >
                {codeFailure}
              </span>,
            ]
          : signIn && oneTimeCode && frame.one_time_code_offer
            ? [
                <OneTimeCodeEntry
                  key="one-time-code"
                  offer={oneTimeCode}
                  origin={frame.one_time_code_origin ?? site}
                  disabled={expired}
                />,
              ]
            : []),
      ]}
      actions={
        <>
          {updateButton}
          {status ? (
            <span className="min-w-0 text-xs text-muted-foreground">
              {status}
            </span>
          ) : null}
          {loadFailure && !notFound ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              className={compactButtonClass()}
              disabled={expired}
              onClick={() => void credentialQuery.refetch()}
            >
              Retry
            </Button>
          ) : null}
          {signIn ? (
            <SignInMyselfButton signIn={signIn} disabled={disabled} />
          ) : null}
        </>
      }
      dismiss={skipDismiss(onSkip, disabled)}
      announcer={
        // Mounted for the card's lifetime so only its text changes; inside an outer live region
        // the visible status is already announced.
        <span
          className="sr-only"
          role={insideLiveRegion ? undefined : "status"}
        >
          {insideLiveRegion ? "" : status || codeFailure}
        </span>
      }
    />
  );
}

// One unresolved ask, drawn as a transcript card, as the tray docked above the composer, or as a
// step of the inline question card. The tray leaves the assistant's words to the transcript marker,
// which sits where the ask was raised.
function AskChrome({
  tray,
  step,
  rootRef,
  message,
  title,
  countdown,
  lines,
  actions,
  dismiss,
  announcer,
}: {
  tray?: AttentionTrayPresentation;
  step?: CredentialStepPresentation;
  rootRef: RefObject<HTMLDivElement>;
  message?: string;
  title: string;
  countdown: ReactNode;
  lines: ReactNode[];
  actions: ReactNode;
  dismiss?: AskDismiss;
  // Outside the collapsible body, so a minimized tray still announces a failure.
  announcer: ReactNode;
}) {
  if (step) {
    return (
      <div ref={rootRef}>
        {step.render({
          message,
          title,
          countdown,
          lines,
          actions,
          dismiss: dismiss
            ? {
                label: dismiss.label,
                ariaLabel: dismiss.ariaLabel,
                onClick: dismiss.onClick,
                disabled: dismiss.disabled,
              }
            : null,
        })}
        {announcer}
      </div>
    );
  }
  const footer = (
    <>
      {actions}
      {dismiss ? <div className="ml-auto">{dismiss.node}</div> : null}
    </>
  );
  if (tray) {
    return (
      <div ref={rootRef}>
        <AttentionTray
          aria-label="Sign-in request"
          title={title}
          wrapTitle
          meta={countdown}
          collapsedTitle="Ember needs to sign in"
          collapsedMeta={countdown}
          collapsed={tray.collapsed}
          onCollapsedChange={tray.onCollapsedChange}
          minimizeLabel="Minimize sign-in request"
          upNext={tray.upNext}
          embedded={tray.embedded}
        >
          <div className="flex min-h-0 flex-col gap-1 overflow-y-auto px-3 pb-2.5 pt-1">
            {lines.map((line, index) => (
              <div key={index}>{line}</div>
            ))}
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border px-3 py-1.5">
            {footer}
          </div>
        </AttentionTray>
        {announcer}
      </div>
    );
  }
  return (
    <div ref={rootRef}>
      <AskMessage message={message} />
      <EmberCard>
        <CardHeader
          icon={<LockClosedIcon className="h-3.5 w-3.5 text-warning" />}
          wrapTitle
          title={title}
          right={countdown}
        />
        <CardBody>
          {lines.map((line, index) => (
            <GutterRow key={index}>{line}</GutterRow>
          ))}
        </CardBody>
        <CardFooter className="flex flex-wrap items-center gap-2">
          {footer}
        </CardFooter>
      </EmberCard>
      {announcer}
    </div>
  );
}

// Where a docked ask was raised: the assistant's words for it, then a pointer to the tray.
export function CredentialAskMarker({ message }: { message?: string }) {
  return (
    <div>
      <AskMessage message={message} />
      <AttentionMarker
        icon={<LockClosedIcon aria-hidden className="size-3.5 shrink-0" />}
        title="Ember needs to sign in"
      />
    </div>
  );
}

// The assistant's own words for the ask, set on the turn's text edge rather than the card's.
function AskMessage({ message }: { message?: string }) {
  if (!message) return null;
  return (
    <p
      className={`${TURN_ROW_INSET} pb-2 text-sm leading-relaxed text-foreground`}
    >
      {message}
    </p>
  );
}

// An https site reads as its host; any other scheme keeps the full origin so it is not mistaken for https.
function siteHost(origin: string): string {
  try {
    const url = new URL(origin);
    return url.protocol === "https:" ? url.host : url.origin;
  } catch {
    return origin;
  }
}

function resolvedSiteCopy(outcome: CredentialPauseHistorical): {
  tone: "done" | "warn";
  title: string;
  meta?: string;
  detail?: string;
} {
  const name = outcome.name ? `'${outcome.name}'` : "This login";
  const savedSites = outcome.savedSites?.length
    ? outcome.savedSites
    : outcome.siteA
      ? [outcome.siteA]
      : [];
  const siteA = savedSites.length
    ? savedSites.map(siteHost).join(", ")
    : "its saved site";
  const siteB = outcome.siteB ? siteHost(outcome.siteB) : "this site";
  if (outcome.outcome === "connected") {
    return {
      tone: "done",
      title: `Allowed ${name} on ${siteB}`,
      meta: `works on ${siteA} and ${siteB}`,
    };
  }
  if (outcome.siteSavedNotConnected) {
    return {
      tone: "warn",
      title: `Saved ${siteB} on ${name}, not connected`,
      detail:
        "The request ended before this login was connected. Ask Ember again to use it.",
    };
  }
  if (outcome.siteAnswer === "no") {
    return {
      tone: "warn",
      title: `Not used on ${siteB}`,
      meta: `${name} stays saved for ${siteA}`,
    };
  }
  if (outcome.siteAnswer) {
    return {
      tone: "warn",
      title: `Couldn't confirm ${siteB} was saved on ${name}`,
      detail: "Check the login on the Credentials page, then ask Ember again.",
    };
  }
  return {
    tone: "warn",
    title: `${name} not used here`,
    meta: "it is saved for another site",
  };
}

function SiteQuestionAsk({
  question,
  tray,
  step,
  rootRef,
  countdown,
  disabled,
  pending,
  insideLiveRegion,
  onAnswer,
  onDismiss,
}: {
  question: CredentialSiteQuestion;
  tray?: AttentionTrayPresentation;
  step?: CredentialStepPresentation;
  rootRef: RefObject<HTMLDivElement>;
  countdown: ReactNode;
  disabled: boolean;
  pending: boolean;
  insideLiveRegion: boolean;
  onAnswer: (answer: CredentialSiteAnswer) => void;
  onDismiss?: () => void;
}) {
  const savedFor = question.saved_sites.map(siteHost).join(", ") || "no site";
  const site = siteHost(question.site);
  const off = disabled || pending;
  const unencrypted =
    question.site.startsWith("http:") &&
    question.saved_sites.some((saved) => saved.startsWith("https:"));
  const lines = question.vault_sourced
    ? [
        <span key="vault" className="text-[11px] leading-relaxed">
          Its sites come from your connected vault, where it is saved for{" "}
          {savedFor}. To use it on {site}, add {site} to it in that vault.
        </span>,
      ]
    : [
        <span key="consent" className="text-[11px] font-medium leading-relaxed">
          Allowing lets Skyvern type this login&apos;s password on {site}, in
          this chat and in every saved run that uses it.
        </span>,
        ...(unencrypted
          ? [
              <span
                key="unencrypted"
                className="text-[11px] font-medium leading-relaxed text-destructive"
              >
                {site} is not https, so the password would be sent without
                encryption.
              </span>,
            ]
          : []),
        <span
          key="kept"
          className="text-[11px] leading-relaxed text-muted-foreground"
        >
          It keeps working on {savedFor}.
        </span>,
      ];
  if (pending) {
    lines.push(
      <span key="pending" className="text-[11px] font-medium">
        Saving the site…
      </span>,
    );
  }
  return (
    <AskChrome
      tray={tray}
      step={step}
      rootRef={rootRef}
      title={`'${question.name}' is saved for ${savedFor}. Use it on ${site}?`}
      countdown={countdown}
      lines={lines}
      actions={
        <>
          {question.vault_sourced ? null : (
            <Button
              type="button"
              size="sm"
              variant="outline"
              className={compactButtonClass()}
              disabled={off}
              onClick={() => onAnswer("add")}
            >
              Allow on {site}
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant="outline"
            className={compactButtonClass()}
            disabled={off}
            onClick={() => onAnswer("no")}
          >
            No
          </Button>
          {onDismiss ? (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className={compactButtonClass()}
              disabled={off}
              onClick={onDismiss}
            >
              Pick another login
            </Button>
          ) : null}
        </>
      }
      announcer={
        <span
          className="sr-only"
          role={insideLiveRegion ? undefined : "status"}
        >
          {pending && !insideLiveRegion ? "Saving the site…" : ""}
        </span>
      }
    />
  );
}

export type ResolvedCredentialCopy = {
  tone: "done" | "warn";
  title: string;
  meta?: string;
  detail?: string;
};

// What an answered ask reads as, for the transcript card and the inline question card's summary alike.
// eslint-disable-next-line react-refresh/only-export-components
export function resolvedCredentialCopy(
  frame: CredentialRequiredFrame,
  resolvedOutcome: CredentialPauseHistorical,
  continued = false,
): ResolvedCredentialCopy {
  const emailSetup = frame.reason === "credential_email_setup";
  const skipped: Omit<ResolvedCredentialCopy, "tone"> = emailSetup
    ? EMAIL_SETUP_SKIP_OUTCOME
    : frame.reason !== "credential_rejected_by_site"
      ? SKIP_OUTCOME
      : frame.credential_binding === "saved_workflow"
        ? BOUND_UPDATE_SKIP_OUTCOME
        : frame.credential_binding
          ? UNBOUND_UPDATE_SKIP_OUTCOME
          : UPDATE_SKIP_OUTCOME;
  // A timeout or user_message with a login is one saved after the request ended and sent as the next message.
  const lateSaved: ResolvedCredentialCopy = {
    tone: "warn",
    title: resolvedOutcome.name
      ? `Saved as ${resolvedOutcome.name}`
      : "Login saved",
    detail:
      "The request ended before this login was connected. Ember gets it in your next message.",
  };
  switch (resolvedOutcome.outcome) {
    case "skipped":
      return { tone: "warn", ...skipped };
    case "timeout":
      if (resolvedOutcome.siteSavedNotConnected) {
        return resolvedSiteCopy(resolvedOutcome);
      }
      if (resolvedOutcome.credentialId) return lateSaved;
      return frame.registration?.outcome === "created_not_connected"
        ? {
            tone: "warn",
            title: `Saved as ${frame.registration.credential_name}, not connected`,
            detail:
              "The request ended before this login was connected. It is on the Credentials page.",
          }
        : {
            tone: "warn",
            ...(emailSetup ? EMAIL_SETUP_TIMEOUT_OUTCOME : TIMEOUT_OUTCOME),
          };
    case "not_admitted":
      if (emailSetup) {
        return {
          tone: "warn",
          title: "Login not connected",
          detail:
            "Ember couldn't use or check this login when you answered. Ask Ember again to use it.",
        };
      }
      return resolvedSiteCopy(resolvedOutcome);
    case "user_message":
      return resolvedOutcome.credentialId
        ? lateSaved
        : {
            tone: "warn",
            title: "Closed: you sent a message",
            meta: skipped.meta,
          };
    case "code_submitted":
      return {
        tone: "done",
        title: "Code entered in the live browser",
        detail:
          "Ember checks the page to see whether you are signed in. The code was not saved, and the saved login was not changed.",
      };
    case "signed_in":
      return {
        tone: "done",
        title: "Signed in for this test only",
        meta: resolvedOutcome.name
          ? `saved as '${resolvedOutcome.name}'`
          : "saved as a browser profile",
        detail: SIGNED_IN_DETAIL,
      };
    case "connected": {
      if (resolvedOutcome.siteAnswer) {
        return resolvedSiteCopy(resolvedOutcome);
      }
      const name = resolvedOutcome.name;
      // A save from the editor does not prove 2FA was added; the retried step says whether it was.
      const title = continued
        ? name
          ? `Continuing with '${name}'…`
          : "Continuing…"
        : frame.reason === "credential_missing_totp"
          ? `Saved ${name ? `'${name}'` : "the credential"}, retrying the verification step`
          : frame.reason === "credential_rejected_by_site"
            ? `Saved ${name ? `'${name}'` : "the credential"}, signing in again`
            : emailSetup
              ? `Using ${name ? `'${name}'` : "this login"}`
              : name
                ? `Credential '${name}' added`
                : "Credential added";
      return {
        tone: "done",
        title,
        detail:
          "Stored encrypted · used to sign in on your behalf · never enters the chat",
      };
    }
    default: {
      // Compile-time exhaustiveness guard: a future CredentialPauseOutcome value fails to typecheck
      // here. Falls back instead of throwing since the outcome comes off the network, where a crash
      // would take down the whole chat pane.
      const _exhaustive: never = resolvedOutcome.outcome;
      void _exhaustive;
      return { tone: "warn", title: "Credential status unavailable" };
    }
  }
}

function ResolvedCredentialCard({
  tone,
  title,
  meta,
  detail,
}: {
  tone: "done" | "warn";
  title: string;
  meta?: string;
  detail?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <EmberCard>
      <CardHeader
        icon={
          tone === "warn" ? (
            <span
              aria-hidden="true"
              className="text-xs font-bold text-amber-700 dark:text-amber-300"
            >
              !
            </span>
          ) : (
            <AppliedCheck />
          )
        }
        title={title}
        meta={meta}
        wrapTitle
        expanded={expanded}
        onToggle={detail ? () => setExpanded((value) => !value) : undefined}
      />
      {expanded && detail ? (
        <CardBody>
          <GutterRow>
            <span className="text-[11px] leading-relaxed text-muted-foreground">
              {detail}
            </span>
          </GutterRow>
        </CardBody>
      ) : null}
    </EmberCard>
  );
}

export function CredentialCard(props: Readonly<CredentialCardProps>) {
  const updateTargetId = UPDATE_ASK_REASONS.includes(props.frame.reason)
    ? props.frame.credential_refs?.[0]
    : undefined;
  if (
    updateTargetId &&
    props.mode === "inline-pause" &&
    !props.resolvedOutcome
  ) {
    if (props.frame.reason === "credential_email_setup") {
      return (
        <CredentialEmailSetupAsk {...props} credentialId={updateTargetId} />
      );
    }
    return (
      <CredentialUpdateAsk
        frame={props.frame}
        credentialId={updateTargetId}
        onUpdateCredential={props.onUpdateCredential}
        onSkip={props.onSkip}
        tray={props.tray}
        step={props.step}
        signIn={props.signIn}
        oneTimeCode={props.oneTimeCode}
      />
    );
  }
  return <CredentialAskCard {...props} />;
}

function CredentialAskCard({
  frame,
  mode,
  resolvedOutcome,
  onConnect,
  onSkip,
  continued = false,
  reloadKey,
  autoBound,
  canChange = false,
  tray,
  step,
  signIn,
  onGenerate,
  offerCredentials = true,
  siteQuestion,
  siteAnswerPending = false,
  onSiteAnswer,
  onDismissSiteQuestion,
}: Readonly<CredentialCardProps>) {
  // Terminal mode never expires by design: its signal carries no timeout/expiry
  // semantics at all, so there is nothing to compare "now" against. Only a
  // richer, timed pause signal has real expiry data, hence gating disablement
  // on inline-pause exclusively.
  const countdownActive =
    mode === "inline-pause" && !resolvedOutcome && Boolean(frame.expires_at);
  const { remainingMs, expired } = useCountdown(
    frame.expires_at ?? "",
    countdownActive,
  );
  const disabled = countdownActive && expired;
  useDemoLoginGuide(
    frame.login_page_urls?.[0],
    !resolvedOutcome && mode !== "auto-bound" && !disabled,
  );

  const credentialGetter = useCredentialGetter();
  const [orgCredentials, setOrgCredentials] = useState<OrgCredentialList>({
    status: "loading",
  });
  const [retryKey, setRetryKey] = useState(0);
  const [search, setSearch] = useState("");
  const [debouncedSearch] = useDebounce(search, 300);
  // The route builds its ILIKE pattern from the literal value, so " Acme " matches no credential
  // named "Acme" and an all-space term matches almost nothing. Trimmed once here and used for the
  // request, the fetch dependency and forSearch alike, matching CredentialCombobox.
  const searchTerm = normalizeSearch(debouncedSearch);
  // Which term's fetch failed, rather than a bare "a search failed": clearing the box searches for
  // the empty term, and a boolean keyed on a non-empty term reads that failure as no failure, which
  // leaves the rows permanently out of step with the box and the picker gone with no way back.
  const [failedSearch, setFailedSearch] = useState<string | null>(null);
  const [rootRef, insideLiveRegion] = useInsideLiveRegion();
  const fetchGeneration = useRef(0);
  // Any credential ask (terminal or inline-pause) lists every org login credential so the user can
  // pick or create. credential_type=password since the card only ever asks for a sign-in; the API
  // returns them most-recent-first (created_at desc), used as-is. Direct getClient fetch, not
  // useCredentialsQuery: the Ember chat's test harness has no QueryClientProvider. Re-fetches when
  // the parent bumps reloadKey (a credential was just created) so the new one appears in the picker.
  // page_size 100 with no pagination, so the picker's search goes to the route's `search` param
  // rather than filtering the page locally: a >100-credential org would otherwise get a confident
  // empty result for a login it owns.
  const isAsk = !resolvedOutcome;
  // An auto-bound receipt only needs the org list when its Change affordance is live; a read-only
  // scrollback receipt must not each fire its own 100-credential fetch.
  const needsCredentialList =
    offerCredentials && isAsk && (mode !== "auto-bound" || canChange);
  useEffect(() => {
    if (!needsCredentialList) return;
    // Generation guard: a fetch superseded by a reloadKey change (or a slow one) must not set state
    // after a newer fetch has started, so a stale response can't overwrite the current list.
    const generation = ++fetchGeneration.current;
    void (async () => {
      try {
        const client = await getClient(credentialGetter);
        const res = await client.get<CredentialApiResponse[]>("/credentials", {
          params: {
            page: 1,
            page_size: CREDENTIAL_PAGE_SIZE,
            credential_type: "password",
            ...(searchTerm ? { search: searchTerm } : {}),
          },
        });
        if (fetchGeneration.current !== generation) return;
        setFailedSearch(null);
        setOrgCredentials({
          status: "ready",
          forSearch: searchTerm,
          credentials: (Array.isArray(res.data) ? res.data : []).map(
            toPickerCredential,
          ),
        });
      } catch (error) {
        if (fetchGeneration.current === generation) {
          // A failed re-fetch (reloadKey bumped, canChange flipped, a search) must keep a list the
          // user can already pick from; only a fetch with nothing to show becomes the error state.
          setOrgCredentials((current) =>
            current.status === "ready" ? current : { status: "error" },
          );
          setFailedSearch(searchTerm);
          // Log only the message: an AxiosError serializes its request config into the console.
          console.error(
            "Failed to load credentials:",
            error instanceof Error ? error.message : String(error),
          );
        }
      }
    })();
  }, [needsCredentialList, reloadKey, retryKey, searchTerm, credentialGetter]);

  // Fetched by id rather than read from the list above: that list is one page narrowed by the
  // search box, so either can drop the one login the ask is about.
  const namedCredentialId =
    offerCredentials && isAsk && mode !== "auto-bound"
      ? (frame.named_credential_id ?? undefined)
      : undefined;
  const [namedCredential, setNamedCredential] =
    useState<PickerCredential | null>(null);
  // Holds the Use button's slot while the lookup runs, so a successful lookup does not move the
  // buttons beside it under a click.
  const [namedLookupPending, setNamedLookupPending] = useState(
    Boolean(namedCredentialId),
  );
  useEffect(() => {
    setNamedCredential(null);
    setNamedLookupPending(Boolean(namedCredentialId));
    if (!namedCredentialId) return;
    let stale = false;
    void (async () => {
      try {
        const client = await getClient(credentialGetter);
        const res = await client.get<CredentialApiResponse>(
          `/credentials/${encodeURIComponent(namedCredentialId)}`,
        );
        if (stale) return;
        if (res.data?.credential_type === "password") {
          setNamedCredential({
            credentialId: namedCredentialId,
            name: res.data.name,
          });
        }
      } catch {
        // The picker still offers every saved login, so a failed lookup leaves a plain ask.
      }
      if (!stale) setNamedLookupPending(false);
    })();
    return () => {
      stale = true;
    };
  }, [namedCredentialId, reloadKey, retryKey, credentialGetter]);

  // The org list is its newest page only, so a suggested login past it is fetched by id, as the named
  // login is, and offered while the search box is empty.
  const missingSuggestedKey =
    offerCredentials &&
    isAsk &&
    orgCredentials.status === "ready" &&
    orgCredentials.forSearch === ""
      ? (frame.credential_refs ?? [])
          .filter(
            (id) =>
              !orgCredentials.credentials.some((c) => c.credentialId === id),
          )
          .join(",")
      : "";
  const [fetchedSuggested, setFetchedSuggested] = useState<PickerCredential[]>(
    [],
  );
  useEffect(() => {
    setFetchedSuggested([]);
    if (!missingSuggestedKey) return;
    let stale = false;
    void (async () => {
      const found: PickerCredential[] = [];
      const client = await getClient(credentialGetter);
      for (const id of missingSuggestedKey.split(",")) {
        try {
          const res = await client.get<CredentialApiResponse>(
            `/credentials/${encodeURIComponent(id)}`,
          );
          if (res.data?.credential_type === "password") {
            found.push(toPickerCredential(res.data));
          }
        } catch {
          // The picker's search still reaches a login this lookup missed.
        }
      }
      if (!stale) setFetchedSuggested(found);
    })();
    return () => {
      stale = true;
    };
  }, [missingSuggestedKey, credentialGetter]);

  const retryCredentialList = () => {
    setOrgCredentials({ status: "loading" });
    setRetryKey((key) => key + 1);
  };
  // Re-runs the current term without dropping to "loading": that would unmount the picker the user
  // is typing in, along with the term itself.
  const retrySearch = () => setRetryKey((key) => key + 1);
  const changeSearch = (term: string) => setSearch(clampSearch(term));

  // The picker offers only rows that answer the term now in the box. A row fetched for an earlier
  // term is offered neither while the next request is in flight (cmdk highlights the first row, so
  // Enter would submit an unrelated login) nor after a failed one.
  const readyList =
    orgCredentials.status === "ready" ? orgCredentials.credentials : [];
  const searchPending =
    orgCredentials.status === "ready" &&
    orgCredentials.forSearch !== normalizeSearch(search);
  // Only while the box still holds the failed term (typing past it is a new search, not a standing
  // complaint about an abandoned one) AND the rows do not already answer it: a re-fetch that failed
  // over rows already matching the box left nothing stale, so it stays a log line.
  const searchFailed =
    searchPending &&
    failedSearch !== null &&
    failedSearch === normalizeSearch(search);
  const pickable = searchPending ? [] : readyList;
  // A full page means the route had more to give, so the list says so rather than reading as the
  // complete set of matches.
  const resultsTruncated = pickable.length >= CREDENTIAL_PAGE_SIZE;
  // Mounted whenever the picker is mid-search, not only when it has rows: unmounting on an empty
  // interim result closes the dropdown and drops the user's focus mid-edit.
  const pickerEngaged = Boolean(search) || searchPending || searchFailed;
  const retryButton = (
    <Button
      type="button"
      size="sm"
      variant="outline"
      className={compactButtonClass()}
      disabled={disabled}
      onClick={retryCredentialList}
    >
      Retry
    </Button>
  );

  if (resolvedOutcome) {
    return (
      <ResolvedCredentialCard
        {...resolvedCredentialCopy(frame, resolvedOutcome, continued)}
      />
    );
  }

  const askedSite = siteQuestion ?? frame.site_question ?? null;
  if (askedSite && mode === "inline-pause" && onSiteAnswer) {
    return (
      <SiteQuestionAsk
        question={askedSite}
        tray={tray}
        step={step}
        rootRef={rootRef}
        countdown={
          countdownActive ? (
            <PauseCountdown remainingMs={remainingMs} expired={expired} />
          ) : null
        }
        disabled={disabled}
        pending={siteAnswerPending}
        insideLiveRegion={insideLiveRegion}
        onAnswer={onSiteAnswer}
        onDismiss={onDismissSiteQuestion}
      />
    );
  }

  if (mode === "auto-bound" && autoBound) {
    // Change re-picks only OTHER credentials (re-picking the bound one fires a redundant continuation).
    // When none are pickable — still loading, or the bound one is the org's only credential — fall back
    // to adding a new credential; a failed fetch also offers Retry so other saved logins stay reachable.
    const others = pickable.filter(
      (credential) => credential.credentialId !== autoBound.credentialId,
    );
    return (
      <div ref={rootRef}>
        <AutoBoundReceipt
          name={autoBound.name}
          canChange={canChange}
          change={
            canChange ? (
              // An active search stays mounted on zero results: unmounting the picker would discard
              // the term the user is still typing and read as "you own nothing by that name".
              others.length > 0 || pickerEngaged ? (
                <CredentialPicker
                  credentials={others}
                  onPick={(credentialId, name) => onConnect(credentialId, name)}
                  search={search}
                  onSearchChange={changeSearch}
                  searchFailed={searchFailed}
                  searchPending={searchPending}
                  resultsTruncated={resultsTruncated}
                  onRetrySearch={retrySearch}
                  triggerLabel="Change"
                  triggerVariant="outline"
                  contentClassName="w-[240px]"
                />
              ) : (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className={compactButtonClass()}
                  onClick={() => onConnect(undefined)}
                >
                  Change
                </Button>
              )
            ) : null
          }
          loadError={
            canChange && orgCredentials.status === "error" ? (
              <div className="flex flex-wrap items-center gap-2 pl-7">
                <span className="text-xs text-muted-foreground">
                  Couldn&apos;t load your other saved logins.
                </span>
                {retryButton}
              </div>
            ) : null
          }
        />
        {/* Mounted for the card's lifetime so only its text changes: a live region that appears
            already holding its text is read as ordinary new content and never announced. It carries
            the search failure too, whose visible text sits in a portaled popover no region reaches. */}
        <span
          className="sr-only"
          role={insideLiveRegion ? undefined : "status"}
        >
          {searchFailed
            ? SEARCH_FAILED_ANNOUNCEMENT
            : !insideLiveRegion &&
                canChange &&
                orgCredentials.status === "error"
              ? "Couldn't load your other saved logins."
              : ""}
        </span>
      </div>
    );
  }

  const site = siteFromLoginPageUrls(frame.login_page_urls);
  const registration = frame.registration ?? null;
  const offerGenerate = Boolean(
    registration && onGenerate && !registration.attempted,
  );
  const registrationLines = registration
    ? [
        <span key="destination" className="text-[11px] leading-relaxed">
          Sign-up page: {frame.login_page_urls?.[0] ?? site}
        </span>,
        <span key="username" className="text-[11px] leading-relaxed">
          Username: {registration.username}
        </span>,
        <span key="saved-as" className="text-[11px] leading-relaxed">
          Saved as: {registration.credential_name}
        </span>,
        ...(registration.outcome
          ? [
              <span key="outcome" className="text-[11px] font-medium">
                {registration.outcome === "rejected"
                  ? "Nothing was saved — the credential couldn't be created. Pick or add a login instead."
                  : registration.outcome === "created_not_connected"
                    ? `Saved as ${registration.credential_name}, not connected.`
                    : "The vault didn't confirm the save. Check your credentials before adding another."}
              </span>,
            ]
          : []),
      ]
    : [];
  const connectVariant =
    (signIn && frame.signing_in) ||
    offerGenerate ||
    namedCredential ||
    namedLookupPending
      ? "secondary"
      : "default";
  const connectButton = (
    <Button
      type="button"
      size="sm"
      variant={connectVariant}
      className={compactButtonClass(connectVariant)}
      disabled={disabled}
      onClick={() => onConnect(undefined)}
      data-tour="credential-connect"
    >
      Add credential
    </Button>
  );
  if (signIn && frame.signing_in) {
    return (
      <ManualSignInAsk
        frame={frame}
        site={site}
        tray={tray}
        step={step}
        countdown={
          <PauseCountdown remainingMs={remainingMs} expired={expired} />
        }
        disabled={disabled}
        signIn={signIn}
        onCancel={onSkip}
        alternative={offerCredentials ? connectButton : null}
        saveFailedFallback=", or connect a credential"
      />
    );
  }
  return (
    <AskChrome
      tray={tray}
      step={step}
      rootRef={rootRef}
      message={frame.message}
      title={
        registration
          ? `Create a login for ${site}`
          : `Ember needs to sign in to ${site}`
      }
      countdown={
        countdownActive ? (
          <PauseCountdown remainingMs={remainingMs} expired={expired} />
        ) : null
      }
      lines={[
        <span
          key="why"
          className="text-[11px] leading-relaxed text-muted-foreground"
        >
          {CREDENTIAL_WHY_LINE_BY_REASON[frame.reason] ?? SIGN_IN_WHY_LINE}
        </span>,
        ...registrationLines,
        ...(namedCredential
          ? [
              <span
                key="named"
                className="break-words text-[11px] font-medium leading-relaxed"
              >
                Ember wants to use this login ({namedCredential.credentialId})
                on {site}. Check that is the right site before you confirm.
              </span>,
            ]
          : []),
        ...(signIn ? [<SignInScopeLine key="sign-in-scope" />] : []),
        ...(mode === "terminal"
          ? [
              <span
                key="continue"
                className="text-[11px] font-medium leading-relaxed"
              >
                Connect a credential and I&apos;ll continue.
              </span>,
            ]
          : []),
      ]}
      actions={
        <>
          {offerGenerate ? (
            <Button
              type="button"
              size="sm"
              className={compactButtonClass()}
              disabled={disabled}
              onClick={() => onGenerate?.()}
            >
              Generate and save
            </Button>
          ) : null}
          {offerCredentials && namedCredential ? (
            <Button
              type="button"
              size="sm"
              disabled={disabled}
              // Wraps rather than truncates: the site is what the click agrees to.
              className="h-auto min-h-7 max-w-full whitespace-normal break-words px-2 py-1 text-left"
              onClick={() =>
                onConnect(namedCredential.credentialId, namedCredential.name)
              }
            >
              Use &apos;{namedCredential.name}&apos; on {site}
            </Button>
          ) : offerCredentials && namedLookupPending ? (
            <Button
              type="button"
              size="sm"
              className={compactButtonClass()}
              disabled
            >
              Use saved login
            </Button>
          ) : null}
          {offerCredentials ? connectButton : null}
          {offerCredentials &&
          orgCredentials.status === "ready" &&
          (pickable.length > 0 || pickerEngaged) ? (
            <CredentialPicker
              credentials={
                searchPending || normalizeSearch(search)
                  ? pickable
                  : [...pickable, ...fetchedSuggested]
              }
              suggestedIds={frame.credential_refs}
              suggestedUsage={frame.suggested_credential_usage}
              disabled={disabled}
              onPick={(credentialId, name) => onConnect(credentialId, name)}
              search={search}
              onSearchChange={changeSearch}
              searchFailed={searchFailed}
              searchPending={searchPending}
              resultsTruncated={resultsTruncated}
              onRetrySearch={retrySearch}
            />
          ) : null}
          {offerCredentials && orgCredentials.status === "loading" ? (
            <span className="text-xs text-muted-foreground">
              Loading saved logins…
            </span>
          ) : null}
          {offerCredentials && orgCredentials.status === "error" ? (
            <>
              <span className="text-xs text-muted-foreground">
                Couldn&apos;t load your saved logins.
              </span>
              {retryButton}
            </>
          ) : null}
          {signIn ? (
            <SignInMyselfButton signIn={signIn} disabled={disabled} />
          ) : null}
        </>
      }
      dismiss={skipDismiss(onSkip, disabled)}
      announcer={
        // Mounted for the card's lifetime so only its text changes: a live region that appears
        // already holding its text is read as ordinary new content and never announced. Inside an
        // outer live region it takes no role and repeats nothing that region already contains,
        // only the search failure, whose visible text sits in a portaled popover.
        <span
          className="sr-only"
          role={insideLiveRegion ? undefined : "status"}
        >
          {offerCredentials && searchFailed
            ? SEARCH_FAILED_ANNOUNCEMENT
            : insideLiveRegion
              ? ""
              : offerCredentials && orgCredentials.status === "loading"
                ? "Loading saved logins…"
                : offerCredentials && orgCredentials.status === "error"
                  ? "Couldn't load your saved logins."
                  : ""}
        </span>
      }
    />
  );
}

function SignInScopeLine({
  remedy = "connect a credential",
}: {
  remedy?: string;
}) {
  return (
    <span className="text-[11px] leading-relaxed text-muted-foreground">
      {`Signing in yourself works for this test. Later runs usually won't stay signed in — ${remedy} so every run can sign in.`}
    </span>
  );
}

// The code lives only in this component's state and goes straight to the request; it is cleared once sent.
function OneTimeCodeEntry({
  offer,
  origin,
  disabled,
}: {
  offer: OneTimeCodeOffer;
  origin: string;
  disabled: boolean;
}) {
  const [code, setCode] = useState("");
  // Authenticator apps show codes as "123 456"; the server refuses a code with any whitespace.
  const trimmed = code.replace(/\s/g, "");
  const longEnough = trimmed.replace(/[^\p{L}\p{N}]/gu, "").length >= 4;
  const submit = async () => {
    const sent = trimmed;
    setCode("");
    await offer.onSubmit(sent);
  };
  return (
    <form
      className="ph-no-capture flex min-w-0 flex-wrap items-center gap-2"
      data-private
      onSubmit={(event) => {
        event.preventDefault();
        if (longEnough) void submit();
      }}
    >
      <Input
        type="password"
        autoComplete="one-time-code"
        aria-label={`One-time code for ${origin}`}
        placeholder="Have a code? Enter it here"
        maxLength={32}
        className="ph-no-capture h-7 w-48 text-xs"
        data-private
        value={code}
        disabled={disabled || offer.busy}
        onChange={(event) => setCode(event.target.value)}
      />
      <Button
        type="submit"
        size="sm"
        variant="outline"
        className={compactButtonClass()}
        disabled={disabled || offer.busy || !longEnough}
      >
        {offer.busy ? "Entering code…" : "Enter code"}
      </Button>
    </form>
  );
}

function SignInMyselfButton({
  signIn,
  disabled,
}: {
  signIn: ManualSignInOffer;
  disabled: boolean;
}) {
  return (
    <Button
      type="button"
      size="sm"
      variant="link"
      className={`${compactButtonClass("link")} text-blue-600 dark:text-blue-400`}
      disabled={disabled || signIn.busy}
      onClick={signIn.onStart}
    >
      Sign in myself (this test only)
    </Button>
  );
}

// The card while the user signs in to the live browser themselves; Cancel answers the card as a skip.
function ManualSignInAsk({
  frame,
  site,
  tray,
  step,
  countdown,
  disabled,
  signIn,
  onCancel,
  alternative,
  saveFailedFallback = "",
}: {
  frame: CredentialRequiredFrame;
  site: string;
  tray?: AttentionTrayPresentation;
  step?: CredentialStepPresentation;
  countdown: ReactNode;
  disabled: boolean;
  signIn: ManualSignInOffer;
  onCancel: () => void;
  alternative?: ReactNode;
  saveFailedFallback?: string;
}) {
  const [rootRef, insideLiveRegion] = useInsideLiveRegion();
  const notFound = signIn.saveFailed
    ? `Couldn't save your sign-in. Click Done to try again${saveFailedFallback}.`
    : signIn.notFoundHost
      ? `No sign-in found for ${signIn.notFoundHost}. Sign in, then click Done again.`
      : "";
  return (
    <AskChrome
      tray={tray}
      step={step}
      rootRef={rootRef}
      message={frame.message}
      title={`Sign in to ${site} in the browser`}
      countdown={countdown}
      lines={[
        <span
          key="how"
          className="text-[11px] leading-relaxed text-muted-foreground"
        >
          {
            "Use the browser to sign in, including any verification code, then click Done. This sign-in is for this test; later runs usually won't stay signed in. No password is stored."
          }
        </span>,
        ...(notFound
          ? [
              <span key="not-found" className="text-[11px] font-medium">
                {notFound}
              </span>,
            ]
          : []),
      ]}
      actions={
        <>
          <Button
            type="button"
            size="sm"
            className={compactButtonClass()}
            disabled={disabled || signIn.busy}
            onClick={signIn.onDone}
          >
            {signIn.busy ? "Saving sign-in…" : "Done"}
          </Button>
          {alternative}
        </>
      }
      dismiss={{
        label: "Cancel",
        onClick: () => onCancel(),
        disabled: disabled || signIn.busy,
        node: (
          <Button
            type="button"
            size="sm"
            variant="outline"
            className={compactButtonClass()}
            onClick={() => onCancel()}
            disabled={disabled || signIn.busy}
          >
            Cancel
          </Button>
        ),
      }}
      announcer={
        <span
          className="sr-only"
          role={insideLiveRegion ? undefined : "status"}
        >
          {insideLiveRegion ? "" : notFound}
        </span>
      }
    />
  );
}

function AutoBoundReceipt({
  name,
  canChange,
  change,
  loadError,
}: {
  name: string;
  canChange: boolean;
  change: ReactNode;
  loadError: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <EmberCard>
      <CardHeader
        icon={<AppliedCheck />}
        title={<span title={name}>Using credential &apos;{name}&apos;</span>}
        actions={change}
        expanded={expanded}
        onToggle={() => setExpanded((value) => !value)}
      />
      {expanded || loadError ? (
        <CardBody>
          {expanded ? (
            <GutterRow>
              <span className="text-[11px] leading-relaxed text-muted-foreground">
                {canChange
                  ? "Auto-selected to sign in on your behalf — Change it if this isn't right."
                  : "Auto-selected to sign in on your behalf."}
              </span>
            </GutterRow>
          ) : null}
          {loadError}
        </CardBody>
      ) : null}
    </EmberCard>
  );
}
