import type { GmailLabelChoice } from "@/hooks/useGmailLabels";

// The server refuses these on save, so the lists leave them out.
const SOURCES_REFUSED = ["SENT", "DRAFT"];
const TARGETS_REFUSED = [...SOURCES_REFUSED, "SPAM", "TRASH"];

export function refusedAsMoveSource({ value }: GmailLabelChoice): boolean {
  return SOURCES_REFUSED.includes(value);
}

export function refusedAsLabelTarget({ value }: GmailLabelChoice): boolean {
  return TARGETS_REFUSED.includes(value);
}
