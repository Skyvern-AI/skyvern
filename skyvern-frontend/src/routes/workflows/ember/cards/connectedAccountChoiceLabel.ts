import type { ConnectedAccountChoice } from "../emberTypes";

export function connectedAccountChoiceLabel(
  choice: ConnectedAccountChoice,
  choices: ConnectedAccountChoice[],
) {
  const suffix = `Connection …${choice.connection_id.slice(-8)}`;
  const emailAddress = choice.email_address?.trim();
  if (!emailAddress) return suffix;
  const duplicate = choices.some(
    (candidate) =>
      candidate.connection_id !== choice.connection_id &&
      candidate.name === choice.name &&
      candidate.email_address?.trim() === emailAddress,
  );
  return duplicate ? `${emailAddress} · ${suffix}` : emailAddress;
}

// A marked choice names one account with no list to compare against, so the id suffix is always shown.
export function markedAccountLabel(account: ConnectedAccountChoice) {
  const emailAddress = account.email_address?.trim();
  const suffix = `Connection …${account.connection_id.slice(-8)}`;
  return `Uses ${account.name} · ${emailAddress ? `${emailAddress} · ` : ""}${suffix}`;
}
