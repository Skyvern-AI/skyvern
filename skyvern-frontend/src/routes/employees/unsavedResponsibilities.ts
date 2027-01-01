import {
  type DraftLine,
  linesWithText,
  sameLines,
  type SavedLine,
  tidy,
  toDraftLines,
} from "@/routes/employees/responsibilityLines";
import type { Responsibilities } from "@/routes/employees/types";

export type UnsavedResponsibilities = {
  saved: { version: number; lines: Required<DraftLine>[] };
  mine: DraftLine[];
  // The server may have stored these all the same, and only its answer got lost.
  unanswered: DraftLine[][];
  // Somebody else's newer text. This person has to choose.
  theirs?: Responsibilities;
};

function storageKey(employeeId: string) {
  return `skyvern.unsavedResponsibilities:${employeeId}`;
}

export function isUnsaved({
  saved,
  mine,
  unanswered,
  theirs,
}: UnsavedResponsibilities) {
  return (
    !!theirs ||
    unanswered.length > 0 ||
    !sameLines(linesWithText(mine), saved.lines)
  );
}

export function readUnsaved(
  employeeId: string,
): UnsavedResponsibilities | null {
  try {
    const entry = sessionStorage.getItem(storageKey(employeeId));
    const state: UnsavedResponsibilities | null = entry && JSON.parse(entry);
    return state && { ...state, mine: tidy(state.mine) };
  } catch {
    return null;
  }
}

export function storeUnsaved(
  employeeId: string,
  state: UnsavedResponsibilities | null,
): void {
  try {
    const key = storageKey(employeeId);
    if (state && isUnsaved(state))
      sessionStorage.setItem(key, JSON.stringify(state));
    else sessionStorage.removeItem(key);
  } catch {
    return;
  }
}

// The page shows this version, and nothing is unsaved.
export function asSaved(
  { version, lines }: { version: number; lines: SavedLine[] },
  onScreen?: DraftLine[],
): UnsavedResponsibilities {
  const saved = { version, lines: toDraftLines(lines, onScreen) };
  return { saved, mine: tidy(saved.lines), unanswered: [] };
}

// This version says word for word what the page has sent. What this person has
// typed since then stays.
export function stored(
  { mine }: UnsavedResponsibilities,
  sent: DraftLine[],
  { version, lines }: Responsibilities,
): UnsavedResponsibilities {
  const answer = toDraftLines(lines);
  const ids = new Map(sent.map(({ key }, i) => [key, answer[i]!.id]));
  const next = mine.map((line) => ({ ...line, id: ids.get(line.key) }));
  return {
    saved: { version, lines: toDraftLines(lines, next) },
    mine: next,
    unanswered: [],
  };
}

// Two people's texts are never joined: either this one is known, or somebody chooses.
export function receive(
  state: UnsavedResponsibilities,
  newest: Responsibilities,
  hasCursor: boolean,
): UnsavedResponsibilities {
  const { theirs, ...draft } = state;
  const { saved, mine, unanswered } = draft;
  if (newest.version <= saved.version) return state;
  if (theirs && newest.version < theirs.version) return state;
  // Each save makes one version, so only the next one can be a lost answer.
  const isNext = newest.version === saved.version + 1;
  const known = unanswered.length ? (isNext ? unanswered : []) : [saved.lines];
  // In the middle of an edit, the words can be the same for a moment only.
  const texts = hasCursor ? known : [linesWithText(mine), ...known];
  const incoming = toDraftLines(newest.lines);
  const same = texts.find((lines) => sameLines(lines, incoming));
  if (same) return stored(draft, same, newest);
  if (theirs?.version === newest.version) return state;
  if (isUnsaved(state)) return { ...draft, theirs: newest };
  return hasCursor ? state : asSaved(newest, mine);
}
