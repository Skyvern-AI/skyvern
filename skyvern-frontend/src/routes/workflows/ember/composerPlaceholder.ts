// The composer's placeholder, as a pure decision so the ask branch is testable without mounting
// the whole chat. Order is precedence: transient states outrank the standing invitation.
export function composerPlaceholder({
  queuedPrompt,
  isLoading,
  emptyChat = false,
  hasSteps = false,
  isWaitingForLiveBrowser,
  isDemonstrating = false,
  latestTurnIsAsk,
  askPartChoices = "none",
  detailPrompt = null,
  skillsAvailable = false,
}: {
  // Whether a send adds to the queued message or replaces it (a programmatic one).
  queuedPrompt: "add" | "replace" | null;
  isLoading: boolean;
  emptyChat?: boolean;
  hasSteps?: boolean;
  isWaitingForLiveBrowser: boolean;
  isDemonstrating?: boolean;
  latestTurnIsAsk: boolean;
  // The question on screen's choices: without any the composer is the answer, and typing never
  // clears a picked one, so text sent after a pick goes alongside it rather than replacing it.
  askPartChoices?: "none" | "unpicked" | "picked";
  // What the picked choice still needs typed, which outranks the generic invitations.
  detailPrompt?: string | null;
  skillsAvailable?: boolean;
}): string {
  if (isDemonstrating) return "Add context Ember can't see…";
  if (queuedPrompt === "add") return "Add to the queued message…";
  if (queuedPrompt === "replace") return "Type to replace the queued message…";
  if (isLoading) return "Type to queue a message…";
  if (emptyChat)
    return hasSteps
      ? "Tell Ember what to change. For example: Save the invoice in Google Drive too."
      : "Describe the job and the website. For example: Download the newest invoice from our supplier portal.";
  if (isWaitingForLiveBrowser) return "Type a prompt to send when ready...";
  // While a question is pending the composer is the text field for the question on screen, so
  // it says so rather than inviting an unrelated new request.
  if (latestTurnIsAsk && detailPrompt) return detailPrompt;
  if (latestTurnIsAsk)
    return askPartChoices === "picked"
      ? "Add details…"
      : askPartChoices === "unpicked"
        ? "Or type your own…"
        : "Type your answer…";
  return skillsAvailable
    ? "Tell Ember what to change, or type / for skills…"
    : "Tell Ember what to change…";
}
