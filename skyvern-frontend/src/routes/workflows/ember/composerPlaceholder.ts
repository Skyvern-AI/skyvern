// The composer's placeholder, as a pure decision so the ask branch is testable without mounting
// the whole chat. Order is precedence: transient states outrank the standing invitation.
export function composerPlaceholder({
  queuedPrompt,
  isLoading,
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
  // What is typed while a question is open answers it, and never joins the queue.
  if (queuedPrompt && !latestTurnIsAsk)
    return queuedPrompt === "add"
      ? "Add to the queued message…"
      : "Type to replace the queued message…";
  if (isLoading) return "Type to queue a message…";
  // While a question is pending the composer is the text field for the question on screen, so
  // it says so rather than inviting an unrelated new request.
  if (latestTurnIsAsk && detailPrompt) return detailPrompt;
  if (latestTurnIsAsk)
    return askPartChoices === "picked"
      ? "Add details…"
      : askPartChoices === "unpicked"
        ? "Or type your own…"
        : "Type your answer…";
  if (isWaitingForLiveBrowser) return "Type a prompt to send when ready...";
  return skillsAvailable
    ? "Tell Ember what to do, or type / for skills…"
    : "Tell Ember what to do";
}
