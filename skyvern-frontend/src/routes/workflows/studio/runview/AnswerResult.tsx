import {
  CheckCircledIcon,
  CheckIcon,
  CircleBackslashIcon,
  CrossCircledIcon,
  HandIcon,
} from "@radix-ui/react-icons";

import { Status } from "@/api/types";
import { compactLocalDateTime, parseServerDate } from "@/util/timeFormat";
import { cn } from "@/util/utils";

import type { BlockInPane } from "./BlockResultViews";
import { filledIn, inWords, textOf, textsOf } from "./blockResult";

function answerTime({ created_at, modified_at, status }: BlockInPane["block"]) {
  const start = parseServerDate(created_at);
  if (!start) return null;
  if (status === Status.Running || status === Status.Paused) {
    const today = start.toDateString() === new Date().toDateString();
    const time = today
      ? start.toLocaleTimeString(undefined, {
          hour: "numeric",
          minute: "2-digit",
        })
      : compactLocalDateTime(created_at);
    return `Since ${time}`;
  }
  // The server sends no duration for a question, only when its row last changed.
  const end = parseServerDate(modified_at);
  if (!end || end < start) return null;
  const minutes = Math.floor((end.getTime() - start.getTime()) / 60_000);
  return `${compactLocalDateTime(modified_at)} · after ${minutes > 0 ? inWords(minutes * 60) : "less than a minute"}`;
}

export function AnswerResult({ result }: { result: BlockInPane }) {
  const { block, view, definition } = result;
  const settings =
    definition?.block_type === "human_interaction" ? definition : null;
  const answered = block.status === Status.Completed;
  const waiting =
    block.status === Status.Running || block.status === Status.Paused;
  const canceled = block.status === Status.Canceled;
  const yes = textOf(block.positive_descriptor) ?? "Approve";
  const no = textOf(block.negative_descriptor) ?? "Reject";
  const question =
    textOf(block.instructions) ??
    textOf(block.body) ??
    filledIn(settings?.body);
  const recipients = textsOf(block.recipients ?? settings?.recipients).filter(
    filledIn,
  );
  const time = answerTime(block);
  const headline = answered
    ? view?.decidedBy
      ? `${view.decidedBy} chose “${yes}”`
      : `The answer was “${yes}”`
    : waiting
      ? "Waiting for an answer"
      : view?.sentence;
  const Icon = answered
    ? CheckCircledIcon
    : waiting
      ? HandIcon
      : canceled
        ? CircleBackslashIcon
        : CrossCircledIcon;

  return (
    <div className="flex size-full min-w-0 flex-col gap-7 overflow-auto p-6 text-foreground">
      <section className="shrink-0 space-y-2">
        <h2 className="flex items-start gap-2 text-balance text-2xl font-semibold">
          <Icon
            aria-hidden
            className={cn(
              "mt-1 size-6 shrink-0",
              answered
                ? "text-success"
                : waiting
                  ? "text-amber-600 dark:text-amber-400"
                  : canceled
                    ? "text-muted-foreground"
                    : "text-destructive",
            )}
          />
          <span className="min-w-0 break-words">{headline}</span>
        </h2>
        {time ? <p className="text-sm text-muted-foreground">{time}</p> : null}
      </section>
      <section className="shrink-0 space-y-4 rounded-lg bg-slate-elevation3 p-5">
        {question ? (
          <p className="whitespace-pre-wrap break-words text-lg">{question}</p>
        ) : null}
        {!waiting ? (
          <div className="flex flex-wrap gap-2">
            {[yes, no].map((label, index) => {
              const chosen = answered && index === 0;
              return (
                <span
                  key={index}
                  className={cn(
                    "inline-flex min-w-0 items-center gap-1.5 rounded-md border px-3 py-1.5 text-sm",
                    chosen
                      ? "border-transparent bg-success/15 font-medium"
                      : "border-border text-muted-foreground",
                  )}
                >
                  {chosen ? (
                    <CheckIcon
                      aria-label="Chosen"
                      className="size-4 shrink-0 text-success"
                    />
                  ) : null}
                  <span className="min-w-0 break-words">{label}</span>
                </span>
              );
            })}
          </div>
        ) : null}
        {recipients.length ? (
          <p className="break-words border-t border-border pt-4 text-sm text-muted-foreground">
            {/* A failed question is one whose email could not be sent. */}
            {block.status === Status.Failed ? "Recipients:" : "Sent to"}{" "}
            {recipients.join(", ")}
          </p>
        ) : null}
      </section>
    </div>
  );
}
