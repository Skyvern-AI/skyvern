import { isRecord } from "@/util/utils";

import type { EmberMessageFeedback } from "./emberTypes";
import type { TurnNarrativeState } from "./narrativeState";

export const NEXT_STEP_WAYS = ["schedule", "email", "api", "batch"] as const;
export type NextStepWay = (typeof NEXT_STEP_WAYS)[number];

// Comes only with an answer whose test ran the whole agent and worked. `way` is what the person named in their own
// words, null when they named none; `timezone` is the one that they named for `cron`; `brings` is what one run saves,
// for example "invoice".
export type NextStep = Readonly<{
  // False when the call to the small model that reads the chat failed, came too late, came back empty or never
  // started. `way` is then null even if the person named one.
  chatRead: boolean;
  job: string | null;
  brings: string | null;
  way: NextStepWay | null;
  cron: string | null;
  timezone: string | null;
  emailFrom: string | null;
  emailSubject: string | null;
  // The turn that owns the tested draft; null when the saved agent itself ran.
  draftTurnId: string | null;
}>;

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

// The browser's own name for a time zone, or null when it doesn't know the zone.
export function knownTimezone(timeZone: string): string | null {
  try {
    return new Intl.DateTimeFormat("en-US", { timeZone }).resolvedOptions()
      .timeZone;
  } catch {
    return null;
  }
}

export function parseNextStep(raw: unknown): NextStep | null {
  if (!isRecord(raw)) return null;
  const named = text(raw.timezone);
  const timezone = named && knownTimezone(named);
  return {
    chatRead: raw.chatRead === true,
    job: text(raw.job),
    brings: text(raw.brings),
    way: NEXT_STEP_WAYS.find((way) => way === raw.way) ?? null,
    // In another zone than the named one, the agent would start at the wrong time.
    cron: named && !timezone ? null : text(raw.cron),
    timezone,
    emailFrom: text(raw.emailFrom),
    emailSubject: text(raw.emailSubject),
    draftTurnId: text(raw.draftTurnId),
  };
}

export type WorkedTurn = Readonly<{
  turnId: string;
  runId: string;
  step: NextStep;
}>;

// The card belongs to the turn that this browser remembers, else to the newest turn that ran the agent: an older
// success says nothing about a draft whose later test failed.
export function workedTurn(
  messages: ReadonlyArray<{
    narrative?: TurnNarrativeState | null;
    feedback?: EmberMessageFeedback | null;
  }>,
  acceptedTurnIds: ReadonlySet<string>,
  confirmedRuns: ReadonlyArray<string>,
  rememberedTurnId: string | null,
): WorkedTurn | null {
  const ran = messages.filter(
    ({ narrative }) => narrative?.turnId && narrative.turnFacts?.runId,
  );
  const answer = rememberedTurnId
    ? ran.find(({ narrative }) => narrative?.turnId === rememberedTurnId)
    : ran[ran.length - 1];
  const turnId = answer?.narrative?.turnId;
  const runId = answer?.narrative?.turnFacts?.runId;
  const step = answer?.narrative?.nextStep;
  if (!turnId || !runId || !step) return null;
  const { draftTurnId } = step;
  if (draftTurnId !== null && !acceptedTurnIds.has(draftTurnId)) return null;
  // A clean run does not prove a right result, so the person says it: with a thumb on the answer, or by accepting the
  // draft while the app shows its test's output.
  const rating = answer?.feedback?.rating;
  const confirmed = rating ? rating === "up" : confirmedRuns.includes(runId);
  return confirmed ? { turnId, runId, step } : null;
}
