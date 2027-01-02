import {
  useCallback,
  useEffect,
  useId,
  useRef,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { CheckIcon } from "@radix-ui/react-icons";
import { Button } from "@/components/ui/button";
import { cn } from "@/util/utils";
import { OTHER_CHOICE_ID, type QuestionStepper } from "../useQuestionStepper";
import type { QuestionChoice, QuestionInteraction } from "../emberTypes";
import { AttentionTray } from "./AttentionTray";
import { ConnectedAccountChoiceCard } from "./ConnectedAccountChoiceCard";
import type {
  CredentialStepContent,
  CredentialStepPresentation,
  ResolvedCredentialCopy,
} from "./CredentialCard";
import { markedAccountLabel } from "./connectedAccountChoiceLabel";
import { keyedChoiceFor, MAX_KEYED_CHOICES } from "./keyedChoice";

// One tray renders at a time, so the composer can name the prompt it is answering.
export const QUESTION_PROMPT_ID = "ember-question-prompt";
// What the picked choice still needs typed, since a placeholder is not reliably announced.
export const QUESTION_DETAIL_ID = "ember-question-detail";

function useQuestionPicker({
  interaction,
  stepper,
  disabled,
  onAnswerInComposer,
  otherLabel,
  hideOther = false,
  recommendedFirst = false,
}: {
  interaction: QuestionInteraction;
  stepper: QuestionStepper;
  disabled: boolean;
  onAnswerInComposer: () => void;
  otherLabel: string;
  hideOther?: boolean;
  recommendedFirst?: boolean;
}) {
  const advanceRef = useRef<HTMLButtonElement>(null);
  // Back unmounts (or disables) on the first question, so focus moves to Next to keep keyboard
  // users, and the number keys, in the question.
  const focusAdvance = useRef(false);
  useEffect(() => {
    if (!focusAdvance.current) return;
    focusAdvance.current = false;
    advanceRef.current?.focus();
  }, [stepper.index]);
  const total = interaction.parts.length;
  const part = interaction.parts[stepper.index];
  const generated = part?.choices ?? [];
  const ordered = recommendedFirst
    ? [
        ...generated.filter((choice) => choice.recommended),
        ...generated.filter((choice) => !choice.recommended),
      ]
    : generated;
  const choices: QuestionChoice[] =
    ordered.length && !hideOther
      ? [...ordered, { choice_id: OTHER_CHOICE_ID, text: otherLabel }]
      : ordered;
  // Other never costs the generated choices their keys; it is unnumbered when it would be tenth.
  const keyed = generated.length <= MAX_KEYED_CHOICES;
  const advanceHint = stepper.advanceBlocked
    ? "Type your answer in the message box to continue"
    : undefined;

  const pick = (choiceId: string) => {
    if (!part) return;
    const picking = stepper.choices[part.part_id] !== choiceId;
    stepper.toggleChoice(part.part_id, choiceId);
    const needsText =
      choiceId === OTHER_CHOICE_ID ||
      part.choices.some(
        (choice) => choice.choice_id === choiceId && choice.detail_prompt,
      );
    if (picking && needsText) onAnswerInComposer();
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (disabled || !keyed) return;
    const choice = keyedChoiceFor(event, choices);
    if (!choice) return;
    event.preventDefault();
    pick(choice.choice_id);
  };

  const goBack = () => {
    if (stepper.index === 1) focusAdvance.current = true;
    stepper.goTo(stepper.index - 1);
  };

  return {
    advanceRef,
    total,
    part,
    choices,
    keyed,
    advanceHint,
    pick,
    onKeyDown,
    goBack,
  };
}

export function QuestionTray({
  interaction,
  stepper,
  disabled,
  lockReason,
  collapsed,
  onCollapsedChange,
  onSend,
  onSkip,
  onAnswerInComposer,
  onCancel,
  cancelDisabled,
  cancelTitle,
  hideOther,
  upNext,
  embedded,
}: {
  interaction: QuestionInteraction;
  stepper: QuestionStepper;
  disabled: boolean;
  // Why the controls are inert, when that is a hold rather than an in-flight submit. Without it a
  // disabled tray is indistinguishable from a broken one.
  lockReason: string | null;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onSend: () => void;
  onSkip: () => void;
  onAnswerInComposer: () => void;
  onCancel?: () => void;
  cancelDisabled?: boolean;
  cancelTitle?: string;
  // For a question that only its choices can answer.
  hideOther?: boolean;
  upNext?: string | null;
  embedded?: boolean;
}) {
  const titleId = useId();
  const {
    advanceRef,
    total,
    part,
    choices,
    keyed,
    advanceHint,
    pick,
    onKeyDown,
    goBack,
  } = useQuestionPicker({
    interaction,
    stepper,
    disabled,
    onAnswerInComposer,
    otherLabel: "Other",
    hideOther,
  });
  const noun = total === 1 ? "question" : "questions";

  return (
    <AttentionTray
      aria-label="Question parts"
      aria-describedby={titleId}
      data-interaction-id={interaction.interaction_id}
      onKeyDown={onKeyDown}
      title="Ember needs your answer"
      titleId={titleId}
      meta={
        total > 1 ? (
          <span className="tabular-nums text-muted-foreground">
            {stepper.index + 1} of {total}
          </span>
        ) : null
      }
      collapsedTitle={`Ember is waiting on ${total} ${noun}`}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      minimizeLabel="Minimize question"
      upNext={upNext}
      embedded={embedded}
    >
      {/* Stays mounted across steps so Back and Next read the new question to a screen reader
          whose focus is still in the composer. */}
      <span className="sr-only" aria-live="polite">
        {total > 1 && part
          ? `Question ${stepper.index + 1} of ${total}: ${part.prompt}`
          : ""}
      </span>
      {part ? (
        <div
          key={part.part_id}
          data-part-id={part.part_id}
          className="flex min-h-0 flex-col gap-2 overflow-y-auto px-3 pb-2.5 pt-1"
        >
          <p
            id={QUESTION_PROMPT_ID}
            className="whitespace-pre-wrap break-words text-[13.5px] font-medium leading-relaxed"
          >
            {part.prompt}
          </p>
          {choices.length > 0 ? (
            <div className="flex flex-wrap gap-1.5">
              {choices.map((choice, choiceIndex) => {
                const selected =
                  stepper.choices[part.part_id] === choice.choice_id;
                return (
                  <button
                    key={choice.choice_id}
                    type="button"
                    disabled={disabled}
                    aria-pressed={selected}
                    onClick={() => pick(choice.choice_id)}
                    className={cn(
                      "flex max-w-full items-start gap-1.5 rounded-md border border-border bg-slate-elevation3 py-1 pl-1.5 pr-2.5 text-left text-xs transition-colors hover:border-muted-foreground",
                      "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-default disabled:opacity-60 disabled:hover:border-border",
                      "aria-pressed:border-success aria-pressed:bg-accent",
                    )}
                  >
                    {selected ? (
                      <CheckIcon
                        aria-hidden
                        className="size-4 shrink-0 text-success"
                      />
                    ) : keyed && choiceIndex < MAX_KEYED_CHOICES ? (
                      <kbd
                        aria-hidden
                        className="h-4 min-w-4 shrink-0 rounded border border-border px-1 text-center font-mono text-[10px] leading-[14px] text-muted-foreground"
                      >
                        {choiceIndex + 1}
                      </kbd>
                    ) : null}
                    <span className="min-w-0 whitespace-pre-wrap break-words">
                      {choice.text}
                      {choice.account ? (
                        <span className="block text-[10px] text-muted-foreground">
                          {markedAccountLabel(choice.account)}
                        </span>
                      ) : null}
                    </span>
                    {choice.recommended ? (
                      // The space keeps the tag a separate word in the button's accessible name.
                      <span className="shrink-0 self-center rounded bg-badge-neutral px-1.5 text-[10px] font-medium leading-4 text-foreground">
                        {" "}
                        Recommended
                      </span>
                    ) : null}
                  </button>
                );
              })}
            </div>
          ) : null}
          {part.account_choices?.length ? (
            <ConnectedAccountChoiceCard
              choices={part.account_choices}
              selectedConnectionId={stepper.choices[part.part_id] ?? null}
              disabled={disabled}
              onSelect={(connectionId) => pick(connectionId)}
              accountKind={
                part.account_provider === "google" ? "Google" : undefined
              }
              toggleSelection
            />
          ) : part.choices.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              Type your answer in the message box below.
            </p>
          ) : null}
          {stepper.detailPrompt ? (
            <span id={QUESTION_DETAIL_ID} className="sr-only">
              {stepper.detailPrompt}
            </span>
          ) : null}
        </div>
      ) : null}
      <div
        className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 border-t border-border px-3 py-1.5"
        title={lockReason ?? undefined}
      >
        {lockReason ? (
          <span className="min-w-0 truncate text-[11px] text-muted-foreground">
            {lockReason}
          </span>
        ) : onCancel ? (
          <Button
            size="sm"
            variant="ghost"
            className="-ml-2 h-7 px-2 text-xs text-muted-foreground"
            disabled={cancelDisabled}
            title={cancelTitle}
            onClick={onCancel}
          >
            Cancel question
          </Button>
        ) : (
          <span />
        )}
        <div className="ml-auto flex shrink-0 gap-1.5">
          <Button
            size="sm"
            variant="ghost"
            className="h-7"
            disabled={disabled}
            title={lockReason ?? undefined}
            onClick={() => (stepper.isLast ? onSkip() : stepper.skipCurrent())}
          >
            Skip
          </Button>
          {stepper.index > 0 ? (
            <Button
              size="sm"
              variant="outline"
              className="h-7"
              disabled={disabled}
              onClick={goBack}
            >
              Back
            </Button>
          ) : null}
          {stepper.isLast ? (
            <Button
              ref={advanceRef}
              size="sm"
              className="h-7"
              disabled={
                disabled ||
                stepper.answeredCount === 0 ||
                stepper.advanceBlocked
              }
              title={lockReason ?? advanceHint}
              onClick={onSend}
            >
              Send
            </Button>
          ) : (
            <Button
              ref={advanceRef}
              size="sm"
              className="h-7"
              disabled={disabled || stepper.advanceBlocked}
              title={advanceHint}
              onClick={() => stepper.goTo(stepper.index + 1)}
            >
              Next
            </Button>
          )}
        </div>
      </div>
    </AttentionTray>
  );
}

// The pending question inline in the transcript, so the composer can scroll it into view.
export const QUESTION_CARD_ID = "ember-question-card";

const QUESTION_KEY_BADGE =
  "flex size-5 shrink-0 items-center justify-center rounded border border-border font-mono text-[10.5px] text-muted-foreground";
const FOOTER_BUTTON = "h-7 px-2";

// A sign-in Ember needs, asked as one step of the inline question card.
export type InlineCredentialStep = {
  // It arrived before the questions, so it is the first step rather than the last.
  first: boolean;
  // Set once it is answered while the questions are still open; the step then shows it instead.
  outcome: ResolvedCredentialCopy | null;
  // Timed out unanswered. The server sends no outcome for that, so the step keeps its timed-out ask.
  expired: boolean;
  // Whether the card shows this step. Held by the chat, so the composer knows and a remount keeps it.
  open: boolean;
  // Bumped when something outside the card opens the step, so focus follows it into the card.
  focusRequest: number;
  onOpenChange: (open: boolean) => void;
  // Draws the ask (a CredentialCard given `step`); the card supplies the frame through `render`.
  render: (step: CredentialStepPresentation) => ReactNode;
};

function AskCardFrame({
  cardRef,
  primary,
  interactionId,
  describedBy,
  message,
  onKeyDown,
  children,
}: {
  cardRef?: (node: HTMLDivElement | null) => void;
  // The one card the composer and the jump bar point at, so it alone takes the fixed id.
  primary: boolean;
  interactionId?: string;
  describedBy?: string;
  message?: string;
  onKeyDown?: (event: KeyboardEvent<HTMLDivElement>) => void;
  children: ReactNode;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-2">
      {message ? (
        <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
          {message}
        </p>
      ) : null}
      <span className="inline-flex items-center gap-1.5 self-start rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[11px] font-medium text-amber-800 dark:text-yellow-400">
        <span aria-hidden className="size-1.5 rounded-full bg-amber-500" />
        Asking a question
      </span>
      <div
        ref={cardRef}
        id={primary ? QUESTION_CARD_ID : undefined}
        role="group"
        aria-label="Ember's question"
        aria-describedby={describedBy}
        tabIndex={-1}
        data-interaction-id={interactionId}
        onKeyDown={onKeyDown}
        className="flex min-w-0 flex-col overflow-hidden rounded-xl border border-border bg-slate-elevation3 shadow-md focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        {children}
      </div>
    </div>
  );
}

function AskCardFooter({
  counter,
  countdown,
  lockReason,
  children,
}: {
  counter: string | null;
  countdown?: ReactNode;
  lockReason?: string | null;
  children: ReactNode;
}) {
  return (
    <div
      className="flex flex-wrap items-center gap-x-2 gap-y-1.5 border-t border-border px-3 py-2"
      title={lockReason ?? undefined}
    >
      {counter ? (
        <span className="shrink-0 whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {counter}
        </span>
      ) : null}
      {countdown}
      <div className="ml-auto flex shrink-0 gap-1">{children}</div>
    </div>
  );
}

function CredentialStepBody({
  content,
  promptId,
}: {
  content: CredentialStepContent;
  promptId: string;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-2 px-3 pb-2.5 pt-3">
      <p
        id={promptId}
        className="whitespace-pre-wrap break-words text-[13.5px] font-medium leading-relaxed"
      >
        {content.title}
      </p>
      {content.lines.map((line, index) => (
        <div key={index} className="-mt-1 min-w-0 text-[11px] leading-relaxed">
          {line}
        </div>
      ))}
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {content.actions}
      </div>
    </div>
  );
}

function CredentialOutcomeBody({
  outcome,
}: {
  outcome: ResolvedCredentialCopy;
}) {
  return (
    <div className="flex min-w-0 items-start gap-2 px-3 pb-2.5 pt-3 text-[13px] leading-relaxed">
      <span
        aria-hidden
        className={cn(
          "mt-[7px] size-2 shrink-0 rounded-full",
          outcome.tone === "done" ? "bg-emerald-500" : "bg-slate-500",
        )}
      />
      <span className="min-w-0 break-words">
        <span className="font-medium">{outcome.title}</span>
        {outcome.meta ? (
          <span className="text-muted-foreground"> · {outcome.meta}</span>
        ) : null}
      </span>
    </div>
  );
}

function DismissButton({
  dismiss,
}: {
  dismiss: CredentialStepContent["dismiss"];
}) {
  if (!dismiss) return null;
  return (
    <Button
      size="sm"
      variant="secondary"
      className={FOOTER_BUTTON}
      aria-label={dismiss.ariaLabel}
      disabled={dismiss.disabled}
      onClick={dismiss.onClick}
    >
      {dismiss.label}
    </Button>
  );
}

// A sign-in Ember needs while no question is open: the same card, as a single step.
export function CredentialQuestionCard({
  credential,
  cardRef,
}: {
  credential: Pick<InlineCredentialStep, "render">;
  cardRef?: (node: HTMLDivElement | null) => void;
}) {
  const ownPromptId = useId();
  const promptId = cardRef ? QUESTION_PROMPT_ID : ownPromptId;
  return (
    <>
      {credential.render({
        render: (content) => (
          <AskCardFrame
            cardRef={cardRef}
            primary={Boolean(cardRef)}
            describedBy={promptId}
            message={content.message}
          >
            <CredentialStepBody content={content} promptId={promptId} />
            <AskCardFooter counter={null} countdown={content.countdown}>
              <DismissButton dismiss={content.dismiss} />
            </AskCardFooter>
          </AskCardFrame>
        ),
      })}
    </>
  );
}

// The pending question as the last item of Ember's reply. The composer stays its free-text field.
// A sign-in Ember needs at the same time is one more step, placed by when it arrived.
export function QuestionCard({
  interaction,
  stepper,
  disabled,
  lockReason,
  cardRef,
  onSubmit,
  onSkip,
  onAnswerInComposer,
  credential,
}: {
  interaction: QuestionInteraction;
  stepper: QuestionStepper;
  disabled: boolean;
  lockReason: string | null;
  cardRef?: (node: HTMLDivElement | null) => void;
  onSubmit: () => void;
  // Skips the last question and sends what was answered, or the whole question as skipped.
  onSkip: () => void;
  onAnswerInComposer: () => void;
  credential?: InlineCredentialStep | null;
}) {
  const {
    advanceRef,
    total: questionCount,
    part,
    choices,
    keyed,
    advanceHint,
    pick,
    onKeyDown,
    goBack,
  } = useQuestionPicker({
    interaction,
    stepper,
    disabled,
    onAnswerInComposer,
    otherLabel: "Something else",
    recommendedFirst: true,
  });
  const credentialFirst = Boolean(credential?.first);
  const credentialAnswered = Boolean(credential?.outcome);
  const credentialSettled = credentialAnswered || Boolean(credential?.expired);
  const onCredential = Boolean(credential?.open);
  const setCredentialOpen = (open: boolean) => credential?.onOpenChange(open);
  const frameRef = useRef<HTMLDivElement | null>(null);
  const setFrame = useCallback(
    (node: HTMLDivElement | null) => {
      frameRef.current = node;
      cardRef?.(node);
    },
    [cardRef],
  );
  // Swapping between the question, the sign-in and its outcome replaces the card body, so the
  // focused control is gone or reused for another button. Focus goes to the new view's primary
  // action, or the card, unless it is outside the card (the composer, say).
  const view = onCredential
    ? credentialAnswered
      ? "outcome"
      : "ask"
    : "question";
  const shownView = useRef(view);
  const focusAfterCredential = useRef(false);
  const focusRequest = credential?.focusRequest ?? 0;
  const seenFocusRequest = useRef(focusRequest);
  useEffect(() => {
    // Only a count that went up is a request; a replaced sign-in starts its count again at 0.
    const requestedFromOutside = focusRequest > seenFocusRequest.current;
    seenFocusRequest.current = focusRequest;
    if (shownView.current === view && !requestedFromOutside) return;
    shownView.current = view;
    const active = document.activeElement;
    const requested = focusAfterCredential.current || requestedFromOutside;
    focusAfterCredential.current = false;
    if (
      !requested &&
      active &&
      active !== document.body &&
      !frameRef.current?.contains(active)
    )
      return;
    const options = requested ? undefined : { preventScroll: true };
    if (advanceRef.current && !advanceRef.current.disabled)
      advanceRef.current.focus(options);
    else frameRef.current?.focus(options);
  }, [view, advanceRef, focusRequest]);
  // A sign-in answered while it is the first step moves the card on to the questions, once; Back
  // can still return to its outcome, and a remount onto that outcome is not a new answer.
  const answeredSeen = useRef(credentialAnswered);
  useEffect(() => {
    const justAnswered = credentialAnswered && !answeredSeen.current;
    answeredSeen.current = credentialAnswered;
    if (!(justAnswered && credentialFirst && credential?.open)) return;
    credential.onOpenChange(false);
  }, [credentialAnswered, credentialFirst, credential]);
  const total = questionCount + (credential ? 1 : 0);
  const position = onCredential
    ? credentialFirst
      ? 0
      : questionCount
    : stepper.index + (credential && credentialFirst ? 1 : 0);
  const lastStep = position === total - 1;
  const counter = total > 1 ? `${position + 1} of ${total}` : null;
  const skipOnSubmit =
    stepper.answeredCount === 0 && onCredential && credentialSettled;
  const submitDisabled =
    disabled ||
    (stepper.answeredCount === 0 && !skipOnSubmit) ||
    stepper.advanceBlocked;
  const nextDisabled = disabled || stepper.advanceBlocked;
  const swapCredential = (open: boolean) => {
    focusAfterCredential.current = true;
    setCredentialOpen(open);
  };

  const back = () => {
    if (onCredential) swapCredential(false);
    else if (stepper.index === 0 && credential && credentialFirst)
      swapCredential(true);
    else goBack();
  };
  const next = () => {
    if (onCredential) swapCredential(false);
    else if (stepper.isLast) swapCredential(true);
    else stepper.goTo(stepper.index + 1);
  };
  const advance = lastStep ? (
    <Button
      ref={advanceRef}
      size="sm"
      variant="default"
      className={FOOTER_BUTTON}
      disabled={submitDisabled}
      title={lockReason ?? advanceHint}
      onClick={skipOnSubmit ? onSkip : onSubmit}
    >
      Submit
    </Button>
  ) : (
    <Button
      ref={advanceRef}
      size="sm"
      variant="default"
      className={FOOTER_BUTTON}
      disabled={onCredential ? disabled : nextDisabled}
      title={onCredential ? undefined : advanceHint}
      onClick={next}
    >
      Next
    </Button>
  );
  const backButton = (
    <Button
      size="sm"
      variant="secondary"
      className={FOOTER_BUTTON}
      disabled={disabled || position === 0}
      onClick={back}
    >
      Back
    </Button>
  );
  const lock = lockReason ? (
    <p className="px-3 pb-1.5 text-[11px] text-muted-foreground">
      {lockReason}
    </p>
  ) : null;

  if (onCredential && credential) {
    if (credential.outcome) {
      return (
        <AskCardFrame cardRef={setFrame} primary>
          <CredentialOutcomeBody outcome={credential.outcome} />
          {lock}
          <AskCardFooter counter={counter} lockReason={lockReason}>
            {backButton}
            {advance}
          </AskCardFooter>
        </AskCardFrame>
      );
    }
    return (
      <>
        {credential.render({
          render: (content) => (
            <AskCardFrame
              cardRef={setFrame}
              primary
              describedBy={QUESTION_PROMPT_ID}
              message={content.message}
            >
              <CredentialStepBody
                content={content}
                promptId={QUESTION_PROMPT_ID}
              />
              {lock}
              <AskCardFooter
                counter={counter}
                countdown={content.countdown}
                lockReason={lockReason}
              >
                <DismissButton dismiss={content.dismiss} />
                {backButton}
                {advance}
              </AskCardFooter>
            </AskCardFrame>
          ),
        })}
      </>
    );
  }

  return (
    <AskCardFrame
      cardRef={setFrame}
      primary
      interactionId={interaction.interaction_id}
      describedBy={part ? QUESTION_PROMPT_ID : undefined}
      onKeyDown={onKeyDown}
    >
      {/* Stays mounted across steps so Back and Next read the new question to a screen reader
          whose focus is still in the composer. */}
      <span className="sr-only" aria-live="polite">
        {total > 1 && part
          ? `Question ${position + 1} of ${total}: ${part.prompt}`
          : ""}
      </span>
      {part ? (
        <div
          key={part.part_id}
          data-part-id={part.part_id}
          className="flex min-w-0 flex-col gap-2 px-3 pb-2 pt-3"
        >
          <p
            id={QUESTION_PROMPT_ID}
            className="whitespace-pre-wrap break-words text-[13.5px] font-medium leading-relaxed"
          >
            {part.prompt}
          </p>
          {choices.length > 0 ? (
            <div className="-mx-1 flex flex-col">
              {choices.map((choice, choiceIndex) => {
                const selected =
                  stepper.choices[part.part_id] === choice.choice_id;
                return (
                  <button
                    key={choice.choice_id}
                    type="button"
                    disabled={disabled}
                    aria-pressed={selected}
                    onClick={() => pick(choice.choice_id)}
                    className={cn(
                      "flex w-full min-w-0 items-start gap-2.5 rounded-lg px-2 py-1.5 text-left text-[13px] transition-colors hover:bg-slate-elevation4",
                      "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-default disabled:opacity-60 disabled:hover:bg-transparent",
                      "aria-pressed:bg-accent",
                    )}
                  >
                    {selected ? (
                      <span
                        aria-hidden
                        className={cn(
                          QUESTION_KEY_BADGE,
                          "border-emerald-400/60 bg-emerald-500/15 text-emerald-600 dark:text-emerald-300",
                        )}
                      >
                        <CheckIcon className="size-3.5" />
                      </span>
                    ) : (
                      <kbd aria-hidden className={QUESTION_KEY_BADGE}>
                        {keyed && choiceIndex < MAX_KEYED_CHOICES
                          ? choiceIndex + 1
                          : ""}
                      </kbd>
                    )}
                    <span className="flex min-w-0 flex-col gap-0.5 pt-px">
                      <span className="whitespace-pre-wrap break-words">
                        {choice.text}
                        {choice.recommended ? (
                          <span className="text-muted-foreground">
                            {" "}
                            (Recommended)
                          </span>
                        ) : null}
                      </span>
                      {choice.account ? (
                        <span className="text-[11px] text-muted-foreground">
                          {markedAccountLabel(choice.account)}
                        </span>
                      ) : null}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : null}
          {part.account_choices?.length ? (
            <ConnectedAccountChoiceCard
              choices={part.account_choices}
              selectedConnectionId={stepper.choices[part.part_id] ?? null}
              disabled={disabled}
              onSelect={(connectionId) => pick(connectionId)}
              accountKind={
                part.account_provider === "google" ? "Google" : undefined
              }
              toggleSelection
            />
          ) : part.choices.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              Type your answer in the message box below.
            </p>
          ) : null}
          {stepper.detailPrompt ? (
            <span id={QUESTION_DETAIL_ID} className="sr-only">
              {stepper.detailPrompt}
            </span>
          ) : null}
        </div>
      ) : null}
      {lock}
      <AskCardFooter counter={counter} lockReason={lockReason}>
        <Button
          size="sm"
          variant="secondary"
          className={FOOTER_BUTTON}
          disabled={disabled}
          onClick={() => {
            if (lastStep) onSkip();
            else if (stepper.isLast) {
              stepper.skipCurrent();
              swapCredential(true);
            } else stepper.skipCurrent();
          }}
        >
          Skip
        </Button>
        {backButton}
        {advance}
      </AskCardFooter>
    </AskCardFrame>
  );
}
