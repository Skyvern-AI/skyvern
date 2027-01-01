// The job that somebody wrote on our website comes behind the # of the address, which no server sees. This tab keeps it
// for the prompt box of the home, through the sign-up, the card, and a reload, until they send it or open another page.
const KEPT_SENTENCE_KEY = "skyvern.kept-sentence";
const ADDRESS_MARK = "#say=";
// Anybody can write such an address, and a long text could hide an order below the edge of the box. So a longer one
// stays out whole. Nobody can type more than this on the website.
const LONGEST_SENTENCE = 300;

/** Takes the sentence out of the address, so that it reaches neither analytics nor Clerk's own steps there. */
export function keepSentenceFromAddress(): void {
  const { pathname, search, hash } = window.location;
  if (!hash.startsWith(ADDRESS_MARK)) return;
  window.history.replaceState(window.history.state, "", pathname + search);
  try {
    const sentence = decodeURIComponent(hash.slice(ADDRESS_MARK.length))
      // Line breaks, control characters, and everything else that one can't see
      .replace(/[\p{Cc}\p{DI}\p{Z}]+/gu, " ")
      .trim();
    if (sentence && sentence.length <= LONGEST_SENTENCE) {
      window.sessionStorage.setItem(KEPT_SENTENCE_KEY, sentence);
    }
  } catch {
    // Storage can be blocked, or the address was cut inside a letter: the box then stays as it is.
  }
}

export function keptSentence(): string | null {
  try {
    return window.sessionStorage.getItem(KEPT_SENTENCE_KEY);
  } catch {
    return null;
  }
}

export function hasKeptSentence(): boolean {
  return keptSentence() !== null;
}

export function forgetKeptSentence(): void {
  try {
    window.sessionStorage.removeItem(KEPT_SENTENCE_KEY);
  } catch {
    return;
  }
}
