import { isRecord } from "@/util/utils";

import { isTruncationMarker } from "../../workflowRun/responseValueCaps";
import type { FilePage } from "./useFilePages";

type Mark = { left: number; top: number; right: number; bottom: number };

/** Every text and number in what a block returned. */
export function textsIn(value: unknown): Array<string> {
  if (typeof value === "string" || typeof value === "number") {
    return [String(value)];
  }
  if (Array.isArray(value)) return value.flatMap(textsIn);
  return isRecord(value) && !isTruncationMarker(value)
    ? Object.values(value).flatMap(textsIn)
    : [];
}

const SIGNS = /[^\p{L}\p{N}]+/gu;
const FIRST_TO_LAST_LETTER = /[\p{L}\p{N}](?:.*[\p{L}\p{N}])?/su;
// The letters before the sign of a currency, as in "US$".
const COUNTRY = /^\p{L}{1,3}(?=\p{Sc})/u;
const NUMBER_WITH_SIGNS = /^\d+(?:[.,]\d+)+$/;
const THREE_LETTERS = /(?:[\p{L}\p{N}][^\p{L}\p{N}]*){3}/u;

/** "5,500.00" and "5.500,00" are both 5500. */
function plainNumber(number: string): string {
  const last = Math.max(number.lastIndexOf("."), number.lastIndexOf(","));
  // A sign that stands more than once groups the digits, and so does the comma in "5,500".
  const groupsOnly =
    number.indexOf(number.charAt(last)) < last || /^\d+,\d{3}$/.test(number);
  if (groupsOnly) return number.replace(/\D/g, "");
  const decimals = number.slice(last + 1).replace(/0+$/, "");
  return (
    number.slice(0, last).replace(/\D/g, "") + (decimals && `.${decimals}`)
  );
}

/** A word without its case and its signs. "$5,500.00" on a page is the value 5500. */
function plain(word: string): string {
  const small = word.normalize("NFKC").toLowerCase().replace(COUNTRY, "");
  const bare = FIRST_TO_LAST_LETTER.exec(small)?.[0] ?? "";
  return NUMBER_WITH_SIGNS.test(bare)
    ? plainNumber(bare)
    : bare.replace(SIGNS, "");
}

/** Where these texts stand on a page: a box for each line of each place. */
export function marksOn(
  words: FilePage["words"],
  texts: Array<string>,
): Array<Mark> {
  const onPage = words.flatMap(([text, left, top, right, bottom]) => {
    const word = plain(text);
    return word ? [{ text, word, left, top, right, bottom }] : [];
  });
  const starts = new Map<string, Array<number>>();
  onPage.forEach(({ word }, index) => {
    const known = starts.get(word);
    if (known) known.push(index);
    else starts.set(word, [index]);
  });

  const marks = new Map<string, Mark>();
  for (const text of new Set(texts)) {
    const wanted = text.split(/\s+/).map(plain).filter(Boolean);
    for (const start of starts.get(wanted[0] ?? "") ?? []) {
      if (!wanted.every((word, index) => onPage[start + index]?.word === word))
        continue;
      const found = onPage.slice(start, start + wanted.length);
      // A "1" or a "No" stands in many places that are not the value.
      if (!THREE_LETTERS.test(found.map(({ text }) => text).join(""))) continue;
      const lines: Array<Mark> = [];
      for (const { left, top, right, bottom } of found) {
        const line = lines[lines.length - 1];
        // The next word stands beside the last one, and not in another column.
        const goesOn =
          line &&
          left >= line.right &&
          left - line.right < 2 * (line.bottom - line.top) &&
          top < line.bottom &&
          bottom > line.top;
        if (goesOn) {
          line.right = right;
          line.top = Math.min(line.top, top);
          line.bottom = Math.max(line.bottom, bottom);
        } else {
          lines.push({ left, top, right, bottom });
        }
      }
      for (const line of lines) marks.set(Object.values(line).join(" "), line);
    }
  }
  return [...marks.values()];
}
