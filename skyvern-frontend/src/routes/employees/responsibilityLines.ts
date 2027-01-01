import {
  type LineHeading,
  oneLine,
  type ResponsibilityLine,
} from "@/routes/employees/types";
import { nanoid } from "nanoid";

export type DraftLine = {
  key: string;
  id?: string;
  heading: LineHeading;
  text: string;
};
export type SavedLine = Pick<ResponsibilityLine, "id" | "heading" | "text">;
type LineLike = Pick<DraftLine, "heading" | "text">;

export const HEADINGS: LineHeading[] = ["does", "asks_first", "never"];

function inPageOrder<T extends LineLike>(lines: T[]): T[] {
  return HEADINGS.flatMap((heading) =>
    lines.filter((line) => line.heading === heading),
  );
}

export function toDraftLines(
  lines: SavedLine[],
  onScreen: DraftLine[] = [],
): Required<DraftLine>[] {
  const keys = new Map(onScreen.map(({ id, key }) => [id, key]));
  const used = new Set(onScreen.map(({ key }) => key));
  return inPageOrder(lines).map(({ id, heading, text }) => ({
    key: keys.get(id) ?? (used.has(id) ? nanoid() : id),
    id,
    heading,
    text,
  }));
}

export function linesWithText(lines: DraftLine[]): DraftLine[] {
  return inPageOrder(lines)
    .map((line) => ({ ...line, text: oneLine(line.text) }))
    .filter((line) => line.text);
}

function sameWords(a: LineLike, b: LineLike): boolean {
  return a.heading === b.heading && oneLine(a.text) === oneLine(b.text);
}

export function sameLines(a: LineLike[], b: LineLike[]): boolean {
  return a.length === b.length && a.every((line, i) => sameWords(line, b[i]!));
}

// Does this text have the line, below the same heading?
export function hasLine(lines: LineLike[], line: LineLike): boolean {
  return lines.some((other) => sameWords(line, other));
}

// A line that somebody types back word for word is the saved one again.
export function withSavedIds(
  saved: SavedLine[],
  lines: DraftLine[],
): DraftLine[] {
  const used = new Set(lines.map((line) => line.id));
  return lines.map((line) => {
    const match = saved.find(
      (other) => !line.id && !used.has(other.id) && sameWords(line, other),
    );
    if (!match) return line;
    used.add(match.id);
    return { ...line, id: match.id };
  });
}

export function tidy(lines: DraftLine[], cursorKey?: string): DraftLine[] {
  const result = HEADINGS.flatMap((heading) => {
    const group = lines.filter((line) => line.heading === heading);
    const kept = group.filter(
      (line) => line.key === cursorKey || line.text.trim(),
    );
    if (kept.length) return kept;
    return [group[0] ?? { key: nanoid(), heading, text: "" }];
  });
  return result.length === lines.length &&
    result.every((line, i) => line === lines[i])
    ? lines
    : result;
}

export function pastedText(text: string) {
  return text
    .split(/\r\n?|\n/)
    .map((part) => part.trim().replace(/^[-*•] +/, ""))
    .filter(Boolean)
    .join("\n");
}

export function splitLine(
  lines: DraftLine[],
  key: string,
  value: string,
  offset: number,
) {
  const index = lines.findIndex((line) => line.key === key);
  const line = lines[index]!;
  const parts = value === "\n" ? [""] : value.split("\n");
  const before = value.slice(0, offset).split("\n");
  // The part that still says all the old words is the old line. The others are new.
  const old = parts.length === 1 ? 0 : parts.indexOf(line.text);
  const pieces = parts.map((text, i) => ({
    key: i === Math.max(old, 0) ? line.key : nanoid(),
    id: i === old ? line.id : undefined,
    heading: line.heading,
    text,
  }));
  const opensLineAbove = parts.length === 2 && offset === 1 && !parts[0];
  const target = parts.length === 1 || opensLineAbove ? 0 : before.length - 1;
  const next = lines.slice();
  next.splice(index, 1, ...pieces);
  return {
    lines: next,
    cursor: {
      key: pieces[target]!.key,
      offset: before[before.length - 1]!.length,
    },
  };
}

export function joinLine(lines: DraftLine[], key: string) {
  const index = lines.findIndex((line) => line.key === key);
  const line = lines[index]!;
  const above = lines[index - 1];
  const below = lines[index + 1];
  const next = lines.slice();
  if (above?.heading === line.heading) {
    const text = above.text + line.text;
    const old = [above, line].find((part) => part.text === text);
    next.splice(index - 1, 2, { ...above, id: old?.id, text });
    return {
      lines: next,
      cursor: { key: above.key, offset: above.text.length },
    };
  }
  if (!line.text && below?.heading === line.heading) {
    next.splice(index, 1);
    return { lines: next, cursor: { key: below.key, offset: 0 } };
  }
}
