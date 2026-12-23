// PostHog names from before the rename keep their bytes, so funnels stay continuous. New names begin with `ember.`.
export const EMBER_EVENTS = {
  emptyChatShown: "ember.empty_chat.shown",
  emptyChatChatClicked: "ember.empty_chat.chat_clicked",
  messageSent: "copilot.message.sent",
  turnFailed: "copilot.turn.failed",
  turnRecovered: "copilot.turn.recovered",
  turnInterrupted: "copilot.turn.interrupted",
  turnCancelled: "copilot.turn.cancelled",
  proposalAccepted: "copilot.proposal.accepted",
  proposalRejected: "copilot.proposal.rejected",
  autoAcceptToggled: "copilot.auto_accept.toggled",
  paneOpened: "copilot.pane.opened",
  discoverStarted: "copilot.discover.started",
} as const;
