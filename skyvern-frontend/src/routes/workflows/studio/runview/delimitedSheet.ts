import { AMOUNT, sheetOf, type SheetResult } from "./blockResult";

// Only a separator, a line ending or EOF may follow a closing quote.
function rowReader(text: string, separator: string) {
  const field = new RegExp(
    `(?:"((?:[^"]|"")*)"|([^"\\r\\n${separator}]*))(${separator}|\\r\\n?|\\n|$)`,
    "y",
  );
  return (start: number) => {
    field.lastIndex = start;
    const cells: string[] = [];
    for (;;) {
      const match = field.exec(text);
      // Even one row must fit within the sheet's drawing budget.
      if (!match || cells.length >= 20_000) return null;
      cells.push(match[1]?.replace(/""/g, '"') ?? match[2] ?? "");
      if (match[3] !== separator) return { cells, next: field.lastIndex };
    }
  };
}

// Count records of the same width, ignoring separators which yield only one column.
function consistency(read: ReturnType<typeof rowReader>, length: number) {
  const counts = new Map<number, number>();
  let most = 0;
  let start = 0;
  let rows = 0;
  while (start < length && rows < 50) {
    const row = read(start);
    if (!row) return -1;
    const width = row.cells.length;
    if (width > 1) {
      const count = (counts.get(width) ?? 0) + 1;
      counts.set(width, count);
      most = Math.max(most, count);
    }
    rows++;
    start = row.next;
  }
  return most / rows;
}

function isLabel(cell: string) {
  const value = cell.trim();
  return /\p{L}/u.test(value) && !AMOUNT.test(value) && !/^\d/.test(value);
}

export function delimitedSheet(
  source: string,
  tsv: boolean,
): SheetResult | null {
  const text = source.replace(/^\uFEFF/, "");
  if (!text.trim() || text.includes("\0")) return null;
  const separators = tsv ? ["\t", ",", ";"] : [",", ";", "\t"];
  const [best] = separators
    .map((separator) => {
      const read = rowReader(text, separator);
      return { read, score: consistency(read, text.length) };
    })
    .sort((a, b) => b.score - a.score);
  if (!best || best.score < 0) return null;

  // Cache positions, so millions of short rows need no permanent cell arrays.
  const starts: number[] = [];
  let width = 0;
  let possibleHeader = false;
  let hasHeader = false;
  for (let start = 0; start < text.length; ) {
    const row = best.read(start);
    if (!row) return null;
    if (!starts.length) possibleHeader = row.cells.every(isLabel);
    else if (possibleHeader && !hasHeader) {
      hasHeader = row.cells.some((cell) => cell.trim() && !isLabel(cell));
    }
    starts.push(start);
    width = Math.max(width, row.cells.length);
    start = row.next;
  }
  return sheetOf([], starts.length - Number(hasHeader), {
    hasHeader,
    columnCount: width,
    rowCount: starts.length,
    rowAt: (index) => best.read(starts[index] ?? text.length)?.cells ?? [],
  });
}
