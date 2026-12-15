import { useState } from "react";
import {
  ChevronRightIcon,
  LockClosedIcon,
  QuestionMarkCircledIcon,
} from "@radix-ui/react-icons";
import { cn } from "@/util/utils";
import { parseUtcIsoMs } from "../narrativeState";
import type { QuestionInteraction } from "../emberTypes";
import { AttentionMarker } from "./AttentionTray";
import type { ResolvedCredentialCopy } from "./CredentialCard";
import { QuestionPartsCard } from "./QuestionPartsCard";
import { answeredPartIds } from "./questionAnswers";
import { TONE_CLASSES, type Tone } from "./receiptTone";

function questions(count: number): string {
  return count === 1 ? "1 question" : `${count} questions`;
}

function formatAnsweredAt(value: string | null): string | null {
  const ms = parseUtcIsoMs(value);
  if (ms === null) return null;
  return new Date(ms).toLocaleTimeString("en-US", {
    hour: "numeric",
    minute: "2-digit",
  });
}

function receiptHeading(
  interaction: QuestionInteraction,
  inline: boolean,
): {
  tone: Tone;
  title: string;
  detail: string | null;
  at: string | null;
} {
  const total = interaction.parts.length;
  if (interaction.status === "cancelled") {
    return {
      tone: "neutral",
      title: inline ? "Dismissed, nothing sent" : "Question cancelled",
      detail: null,
      at: null,
    };
  }
  if (interaction.status === "interrupted") {
    return {
      tone: "error",
      title: "Question interrupted",
      detail: null,
      at: null,
    };
  }
  const at = formatAnsweredAt(interaction.resolved_at);
  if (interaction.response?.skipped) {
    return {
      tone: "neutral",
      title:
        total === 1
          ? inline
            ? "Skipped"
            : "You skipped the question"
          : `You skipped ${questions(total)}`,
      detail: null,
      at,
    };
  }
  const answered = answeredPartIds(interaction).size;
  if (answered === 0) {
    return { tone: "answered", title: "You replied", detail: null, at };
  }
  if (answered === total) {
    return {
      tone: "answered",
      title: `You answered ${questions(total)}`,
      detail: null,
      at,
    };
  }
  return {
    tone: "answered",
    title: `You answered ${answered} of ${questions(total)}`,
    detail: `${total - answered} skipped`,
    at,
  };
}

function CredentialOutcomeLine({
  outcome,
}: {
  outcome: ResolvedCredentialCopy;
}) {
  return (
    <span className="flex min-w-0 items-start gap-1.5 text-foreground">
      <LockClosedIcon
        aria-hidden
        className="mt-0.5 size-3.5 shrink-0 text-muted-foreground"
      />
      <span className="min-w-0 break-words">
        {outcome.title}
        {outcome.meta ? (
          <span className="text-muted-foreground"> · {outcome.meta}</span>
        ) : null}
      </span>
    </span>
  );
}

const SUMMARY_HEADER =
  "flex min-w-0 items-start gap-2 px-3 py-2.5 text-xs leading-[18px]";

// A sign-in Ember asked for in the inline question card, settled into the questions' summary style.
export function CredentialReceipt({
  outcome,
}: {
  outcome: ResolvedCredentialCopy;
}) {
  const [open, setOpen] = useState(false);
  const classes =
    TONE_CLASSES[outcome.tone === "done" ? "answered" : "neutral"];
  const header = (
    <>
      <span
        aria-hidden
        className={cn("mt-[5px] size-2 shrink-0 rounded-full", classes.dot)}
      />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span
          className={cn("min-w-0 break-words font-semibold", classes.title)}
        >
          {outcome.title}
        </span>
        {outcome.meta ? (
          <span className="min-w-0 break-words text-muted-foreground first-letter:uppercase">
            {outcome.meta}
          </span>
        ) : null}
      </span>
    </>
  );
  return (
    <div
      data-credential-receipt=""
      className={cn(
        "min-w-0 overflow-hidden rounded-xl border shadow-sm",
        classes.card,
      )}
    >
      {outcome.detail ? (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
          className={cn(
            SUMMARY_HEADER,
            "w-full text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
          )}
        >
          {header}
          <ChevronRightIcon
            aria-hidden
            className={cn(
              "mt-0.5 size-3.5 shrink-0 text-muted-foreground transition-transform",
              open && "rotate-90",
            )}
          />
        </button>
      ) : (
        <div className={SUMMARY_HEADER}>{header}</div>
      )}
      {outcome.detail && open ? (
        <p
          className={cn(
            "border-t bg-slate-elevation2 px-3 py-2.5 text-xs leading-relaxed text-muted-foreground",
            outcome.tone === "done" ? "border-emerald-500/25" : "border-border",
          )}
        >
          {outcome.detail}
        </p>
      ) : null}
    </div>
  );
}

// An inline summary remounts when the step fold toggles or its step is re-placed, so its open state
// lives outside the component, keyed by interaction id.
const openSummaries = new Set<string>();

// Where a question sits in the transcript. While it is pending the answer happens in the
// composer's tray, so this row only marks the spot.
// Inline, a settled question stays a raised card in place; its answers open on click. A sign-in
// asked in the same card keeps its outcome on its own line, since it answered no question.
export function QuestionReceipt({
  interaction,
  inline = false,
  credentialOutcomes = [],
}: {
  interaction: QuestionInteraction;
  inline?: boolean;
  credentialOutcomes?: ResolvedCredentialCopy[];
}) {
  const [open, setOpen] = useState(
    () => inline && openSummaries.has(interaction.interaction_id),
  );
  const count = interaction.parts.length;

  if (interaction.status === "pending") {
    return (
      <div data-interaction-id={interaction.interaction_id}>
        <AttentionMarker
          icon={
            <QuestionMarkCircledIcon
              aria-hidden
              className="size-3.5 shrink-0"
            />
          }
          title={`Ember asked ${count === 1 ? "a question" : `${count} questions`}`}
        />
      </div>
    );
  }

  const { tone, title, detail, at } = receiptHeading(interaction, inline);
  const meta = [detail, at].filter(Boolean).join(" · ") || null;
  const classes = TONE_CLASSES[tone];

  if (inline) {
    // Every settled question opens to what Ember asked, so a skipped or dismissed one keeps it too.
    const credentialDetails = credentialOutcomes.flatMap((outcome) =>
      outcome.detail ? [outcome.detail] : [],
    );
    const headerClass = SUMMARY_HEADER;
    const header = (
      <>
        <span
          aria-hidden
          className={cn("mt-[5px] size-2 shrink-0 rounded-full", classes.dot)}
        />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex min-w-0 flex-wrap items-start justify-between gap-x-2">
            <span
              className={cn("min-w-0 break-words font-semibold", classes.title)}
            >
              {title}
            </span>
            {at ? (
              <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                {at}
              </span>
            ) : null}
          </span>
          {detail ? (
            <span className="min-w-0 break-words text-muted-foreground">
              {detail}
            </span>
          ) : null}
          {interaction.status === "interrupted" ? (
            <span className="text-muted-foreground">
              This question's session ended. Send a new message to continue.
            </span>
          ) : null}
          {credentialOutcomes.map((outcome, index) => (
            <CredentialOutcomeLine key={index} outcome={outcome} />
          ))}
        </span>
      </>
    );
    return (
      <div
        data-interaction-id={interaction.interaction_id}
        className={cn(
          "min-w-0 overflow-hidden rounded-xl border shadow-sm",
          classes.card,
        )}
      >
        <button
          type="button"
          aria-expanded={open}
          onClick={() => {
            if (open) openSummaries.delete(interaction.interaction_id);
            else openSummaries.add(interaction.interaction_id);
            setOpen(!open);
          }}
          className={cn(
            headerClass,
            "w-full text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
          )}
        >
          {header}
          <ChevronRightIcon
            aria-hidden
            className={cn(
              "mt-0.5 size-3.5 shrink-0 text-muted-foreground transition-transform",
              open && "rotate-90",
            )}
          />
        </button>
        {open ? (
          <div
            className={cn(
              "border-t bg-slate-elevation2",
              tone === "answered" ? "border-emerald-500/25" : "border-border",
            )}
          >
            <QuestionPartsCard interaction={interaction} summary />
            {credentialDetails.map((credentialDetail, index) => (
              <p
                key={index}
                className="border-t border-border px-3 py-2.5 text-xs leading-relaxed text-muted-foreground"
              >
                {credentialDetail}
              </p>
            ))}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <div
      data-interaction-id={interaction.interaction_id}
      className={cn("min-w-0 overflow-hidden rounded-lg border", classes.card)}
    >
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="flex w-full min-w-0 items-start gap-2 px-3 py-[11px] text-left text-xs focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <ChevronRightIcon
          aria-hidden
          className={cn(
            "mt-0.5 size-3.5 shrink-0 text-muted-foreground transition-transform",
            open && "rotate-90",
          )}
        />
        <span
          aria-hidden
          className={cn("mt-[5px] size-2 shrink-0 rounded-full", classes.dot)}
        />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5 leading-[18px]">
          <span className="min-w-0 break-words">
            <span className={cn("font-semibold", classes.title)}>{title}</span>
            {meta ? (
              <span className="text-muted-foreground"> · {meta}</span>
            ) : null}
          </span>
          {interaction.status === "interrupted" ? (
            <span className="text-muted-foreground">
              This question's session ended. Send a new message to continue.
            </span>
          ) : null}
        </span>
      </button>
      {open ? (
        <div
          className={cn(
            "border-t bg-slate-elevation2",
            tone === "answered" ? "border-emerald-500/25" : "border-border",
          )}
        >
          <QuestionPartsCard interaction={interaction} />
        </div>
      ) : null}
    </div>
  );
}
