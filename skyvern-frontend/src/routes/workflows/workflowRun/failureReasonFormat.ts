import { isKnownStatus } from "@/routes/runs/statusFilterParam";
import { statusIsAFailureType } from "@/routes/tasks/types";

export type FormattedFailureReason = {
  headline: string;
  detail: string | null;
};

const BLOCK_WRAPPER =
  /^.{0,120}?\bblock (?:failed|terminated|timed out)[.:]\s*(?:failure )?reason:\s*/i;

// A website's own words often hold several sentences.
const QUOTED =
  /"[^"\n]*"|“[^”\n]*”|(?<!\w)['‘](?:[^'’\n]|['’](?=\w))*['’](?!\w)/g;

const FIRST_SENTENCE = /^(.{10,120}?[.!])\s+(?=\S)/;

// A quotation makes the sentence longer. Its own full stop ends it only when a new one follows.
const FIRST_SENTENCE_WITH_QUOTATION =
  /^(.{10,220}?[.!](?:["”'’](?=\s+[^\sa-z]))?)\s+(?=\S)/;

function matchFirstSentence(text: string): RegExpMatchArray | null {
  const masked = text.replace(
    QUOTED,
    (quote) => "x".repeat(quote.length - 2) + quote.slice(-2),
  );
  if (masked === text) return text.match(FIRST_SENTENCE);
  // One line of up to 220 characters stays whole. A longer text is cut inside the quotation.
  return (
    masked.match(FIRST_SENTENCE_WITH_QUOTATION) ??
    (/^.{0,220}$/.test(text) ? null : text.match(FIRST_SENTENCE))
  );
}

function unescaped(raw: string): string {
  return raw.replace(/\\n/g, "\n").replace(/\\t/g, "  ").trim();
}

// Block failures arrive wrapped — "login block failed. failure reason: …" or
// "navigation block terminated|timed out. Reason: …" — with literal escape
// sequences.
export function failureCause(raw: string): string {
  const text = unescaped(raw);
  return text.replace(BLOCK_WRAPPER, "").trim() || text;
}

// The wrapper only repeats the block the line already names, so the headline
// leads with the inner cause; the line truncates, so detail keeps all of it.
export function formatFailureReason(raw: string): FormattedFailureReason {
  const text = unescaped(raw);
  const cause = failureCause(text);
  if (cause !== text) {
    return { headline: formatFailureReason(cause).headline, detail: cause };
  }

  // Run-level wrappers ("Setup workflow failed. failure reason: …") name no
  // block, so they stay the headline.
  const nested = text.match(/^(.{0,120}?)[.:]\s*failure reason:\s*/i);
  if (nested?.[1]) {
    const detail = text.slice(nested[0].length).trim();
    return { headline: nested[1].trim(), detail: detail || null };
  }

  // Generic shape: lead with the first sentence when a meaningful remainder
  // follows it. The whitespace lookahead keeps URLs and decimals intact, and a
  // full stop inside quotation marks doesn't end the sentence.
  const sentence = matchFirstSentence(text);
  if (sentence?.[1]) {
    const headline = text.slice(0, sentence[1].length).replace(/[.!]$/, "");
    const detail = text.slice(sentence[0].length).trim();
    if (detail) {
      return { headline, detail };
    }
  }

  return { headline: text, detail: null };
}

export function neverStartedReason(run: {
  status: string;
  started_at: string | null;
  finished_at: string | null;
  failure_reason?: string | null;
}): string | null {
  if (
    run.started_at ||
    !run.finished_at ||
    !run.failure_reason?.trim() ||
    !isKnownStatus(run.status) ||
    !statusIsAFailureType({ status: run.status })
  ) {
    return null;
  }
  return formatFailureReason(run.failure_reason).headline;
}

// Gate for the detail's Show more / Show less toggle: only payloads that the
// collapsed three-line clamp would actually cut.
export function failureDetailIsLong(detail: string): boolean {
  return detail.length > 220 || detail.split("\n").length > 3;
}
