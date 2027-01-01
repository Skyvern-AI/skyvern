import { isRecord } from "@/util/utils";

const CAPITALS = /\b(api|csv|id|pdf|ssn|url|zip)(s?)\b/gi;

// Agents call an input or a field "website_url"; people read "Website URL".
export function readableName(key: string): string {
  const words = key
    .replace(/[_-]+/g, " ")
    .trim()
    .replace(
      CAPITALS,
      (_, word: string, plural: string) =>
        word.toUpperCase() + plural.toLowerCase(),
    );
  return words.charAt(0).toUpperCase() + words.slice(1);
}

// One item of a list. A text is its own name; an object goes by its title or name, else its first text.
export function nameOfItem(item: unknown): string | null {
  const texts = isRecord(item)
    ? [item.title, item.name, ...Object.values(item)]
    : [item];
  const name = texts.find(
    (text): text is string => typeof text === "string" && text.trim() !== "",
  );
  return name?.trim() ?? null;
}
