import { useEffect, useState, type RefObject } from "react";

export type QuestionLayout = "inline" | "docked";

export const QUESTION_LAYOUT_KEY = "ui2.questionLayout";

// Read on every render so flipping the key in devtools takes effect on the next update.
export function questionLayout(): QuestionLayout {
  try {
    return window.localStorage.getItem(QUESTION_LAYOUT_KEY) === "docked"
      ? "docked"
      : "inline";
  } catch {
    return "inline";
  }
}

// Whether the pending question card is inside the transcript's viewport. True without a card or
// without IntersectionObserver, so the reminder bar never shows when it cannot be measured.
export function useQuestionCardVisible(
  card: HTMLElement | null,
  scrollRef: RefObject<HTMLElement>,
): boolean {
  const [visible, setVisible] = useState(true);
  useEffect(() => {
    setVisible(true);
    if (!card || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      ([entry]) => setVisible(entry?.isIntersecting ?? true),
      { root: scrollRef.current },
    );
    observer.observe(card);
    return () => observer.disconnect();
  }, [card, scrollRef]);
  return visible;
}
