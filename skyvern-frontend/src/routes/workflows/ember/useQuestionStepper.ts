import { useState } from "react";

import type {
  QuestionAnswer,
  QuestionInteraction,
  QuestionResponse,
} from "./emberTypes";

// The tray's own last choice. Its answer is the composer text, so it is never sent as a choice.
export const OTHER_CHOICE_ID = "other";
const OTHER_PROMPT = "Type your answer…";

type StepperState = {
  interactionId: string | null;
  index: number;
  choices: Record<string, string>;
  // Text for parts the user has stepped away from. The part on screen keeps its text in the
  // composer, so the composer stays the one free-text field.
  texts: Record<string, string>;
  // Set while the composer is not the field of the part on screen (the card shows its sign-in
  // step); the part's text is then held in `texts` and the composer's own text in `awayText`.
  away: boolean;
  awayText: string;
};

const EMPTY: StepperState = {
  interactionId: null,
  index: 0,
  choices: {},
  texts: {},
  away: false,
  awayText: "",
};

export type QuestionStepper = {
  index: number;
  isLast: boolean;
  choices: Record<string, string>;
  answeredCount: number;
  // The placeholder for text the picked choice needs before the user can move on, or null.
  detailPrompt: string | null;
  advanceBlocked: boolean;
  toggleChoice: (partId: string, choiceId: string) => void;
  goTo: (index: number) => void;
  // Leaves the part on screen unanswered and moves to the next one, if there is one.
  skipCurrent: () => void;
  // Without the part on screen when the user skips it on the last step. No answers at all is
  // an explicit skip of the whole question.
  buildResponse: (options?: { omitCurrent?: boolean }) => QuestionResponse;
};

export function useQuestionStepper(
  interaction: QuestionInteraction | undefined,
  draft: string,
  setDraft: (value: string) => void,
  composerOnPart = true,
): QuestionStepper {
  const [stored, setStored] = useState<StepperState>(EMPTY);
  // The history poll replaces interaction objects every few seconds, so progress is keyed by
  // id rather than identity.
  const interactionId = interaction?.interaction_id ?? null;
  const away = !composerOnPart && interactionId !== null;
  const parts = interaction?.parts ?? [];
  let state = stored;
  // Adjusts state during render, as the chat does when the question changes, so the composer
  // swaps its text before it paints. A new question is stored at once, so a later swap to the
  // sign-in step finds the text typed for it; a gap with no question keeps the last one's progress.
  if (stored.interactionId !== interactionId) {
    state = { ...EMPTY, interactionId, away };
    if (interactionId !== null) setStored(state);
  } else if (stored.away !== away) {
    const partId =
      parts[Math.min(stored.index, Math.max(parts.length - 1, 0))]?.part_id;
    state = away
      ? {
          ...stored,
          away,
          texts: partId ? { ...stored.texts, [partId]: draft } : stored.texts,
        }
      : { ...stored, away, awayText: draft };
    setStored(state);
    setDraft(
      away ? stored.awayText : partId ? (stored.texts[partId] ?? "") : "",
    );
  }
  const index = Math.min(state.index, Math.max(parts.length - 1, 0));
  const currentPartId = parts[index]?.part_id;

  const textFor = (partId: string) =>
    partId === currentPartId && !state.away
      ? draft
      : (state.texts[partId] ?? "");
  const currentText = currentPartId ? textFor(currentPartId) : draft;

  const answersFor = (omitPartId?: string): QuestionAnswer[] =>
    parts.flatMap((part) => {
      if (part.part_id === omitPartId) return [];
      const picked = state.choices[part.part_id];
      const choiceId = picked === OTHER_CHOICE_ID ? undefined : picked;
      const text = textFor(part.part_id);
      if (!choiceId && text === "") return [];
      return [
        {
          part_id: part.part_id,
          ...(choiceId ? { choice_id: choiceId } : {}),
          ...(text !== "" ? { text } : {}),
        },
      ];
    });
  const answers = answersFor();
  const pickedId = currentPartId ? state.choices[currentPartId] : undefined;
  const detailPrompt =
    pickedId === OTHER_CHOICE_ID
      ? OTHER_PROMPT
      : (parts[index]?.choices.find((choice) => choice.choice_id === pickedId)
          ?.detail_prompt ?? null);
  const advanceBlocked = detailPrompt !== null && currentText.trim() === "";

  const toggleChoice = (partId: string, choiceId: string) => {
    const choices = { ...state.choices };
    const previous = choices[partId];
    if (previous === choiceId) delete choices[partId];
    else choices[partId] = choiceId;
    // Text the previous pick asked for answers that pick, so it must not ride along with another.
    const dropText =
      partId === currentPartId &&
      detailPrompt !== null &&
      previous !== undefined &&
      previous !== choiceId;
    setStored({
      ...state,
      choices,
      texts:
        dropText && state.away ? { ...state.texts, [partId]: "" } : state.texts,
    });
    if (dropText && !state.away) setDraft("");
  };

  const goTo = (next: number) => {
    if (!currentPartId || next < 0 || next >= parts.length || next === index)
      return;
    if (next > index && advanceBlocked) return;
    const nextPartId = parts[next]!.part_id;
    setStored({
      ...state,
      index: next,
      texts: { ...state.texts, [currentPartId]: currentText },
    });
    if (!state.away) setDraft(state.texts[nextPartId] ?? "");
  };

  const skipCurrent = () => {
    if (!currentPartId) return;
    const nextIndex = Math.min(index + 1, parts.length - 1);
    const choices = { ...state.choices };
    delete choices[currentPartId];
    setStored({
      ...state,
      index: nextIndex,
      choices,
      texts: { ...state.texts, [currentPartId]: "" },
    });
    if (!state.away)
      setDraft(
        nextIndex === index
          ? ""
          : (state.texts[parts[nextIndex]!.part_id] ?? ""),
      );
  };

  return {
    index,
    isLast: index >= parts.length - 1,
    choices: state.choices,
    answeredCount: answers.length,
    detailPrompt,
    advanceBlocked,
    toggleChoice,
    goTo,
    skipCurrent,
    buildResponse: (options) => {
      const sent = options?.omitCurrent ? answersFor(currentPartId) : answers;
      return sent.length > 0 ? { answers: sent } : { skipped: true };
    },
  };
}
