import { isAxiosError } from "axios";
import type { QuestionAnswer, QuestionInteraction } from "../emberTypes";

// The backend accepts an empty-string text as an answer, so only null means "not answered".
export function hasAnswer(answer: QuestionAnswer | undefined): boolean {
  return answer?.choice_id != null || answer?.text != null;
}

export function answeredPartIds(interaction: QuestionInteraction): Set<string> {
  return new Set(
    (interaction.response?.answers ?? [])
      .filter(hasAnswer)
      .map((answer) => answer.part_id),
  );
}

// A multiple-choice question rather than a review card, so the composer is its text field.
export function isPlainQuestion(interaction: QuestionInteraction): boolean {
  return !(
    interaction.account_group_review ||
    interaction.account_group_cancel ||
    interaction.account_group_resume ||
    interaction.credential_delete_review ||
    interaction.skill_write_review ||
    interaction.workflow_copy_review
  );
}

// The server's own words for a refused copy; without a refusal, the copy may still have been made.
export function copyAnswerFailure(error: unknown): string {
  const response = isAxiosError(error) ? error.response : undefined;
  if (response && [403, 404, 409].includes(response.status)) {
    const detail: unknown = response.data?.detail;
    const message =
      typeof detail === "object" && detail !== null && "message" in detail
        ? detail.message
        : detail;
    if (typeof message === "string") return message;
  }
  return "Your answer may or may not have been received. The chat shows what was recorded.";
}
