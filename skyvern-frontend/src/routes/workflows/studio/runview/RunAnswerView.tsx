import { useState } from "react";

import { firstLines, type RunAnswer, type RunAnswerPart } from "./runAnswer";

// More rows than this open in "Outputs" only.
const MAX_ROWS_HERE = 200;

const linkClassName =
  "rounded text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function AnswerPart({ part }: { part: RunAnswerPart }) {
  if (part.kind === "heading") {
    return <h3 className="pt-1 text-xs font-semibold">{part.name}</h3>;
  }
  if (part.kind === "pair") {
    return (
      <div className="flex gap-3 text-xs leading-5">
        <span className="w-32 shrink-0 text-muted-foreground">{part.name}</span>
        <span className="min-w-0 flex-1 break-words">{part.text}</span>
      </div>
    );
  }
  if (part.kind === "text") {
    return (
      <div className="pb-1">
        {part.name ? (
          <div className="text-xs text-muted-foreground">{part.name}</div>
        ) : null}
        <p className="whitespace-pre-wrap break-words">{part.text}</p>
      </div>
    );
  }
  return (
    <table className="w-full text-left text-xs">
      <thead className="text-muted-foreground">
        <tr>
          {part.columns.map((column) => (
            <th key={column} className="py-1 pl-0 pr-3 font-normal">
              {column}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {part.rows.map((row, at) => (
          <tr key={at} className="border-t border-border/50 align-top">
            {row.map((cell, column) => (
              <td key={column} className="break-words py-1.5 pl-0 pr-3">
                {cell}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

// The rows of the table that is cut, if no text and no other table is left out with them.
function rowsOfCutTable(parts: RunAnswerPart[], first: RunAnswerPart[]) {
  const [table, ...others] = parts.filter(
    (part, at) =>
      part !== first[at] && (part.kind === "text" || part.kind === "table"),
  );
  return table?.kind === "table" &&
    others.length === 0 &&
    first[parts.indexOf(table)]
    ? table.rows.length
    : null;
}

// What a completed run found out, right under its status: the person reads it without a press.
// Keyed by run, step, and whether the Browser pane is open: each starts with its first lines again.
export function RunAnswerView({
  answer,
  inPane,
  onSeeOutputs,
}: {
  answer: RunAnswer;
  // The Browser pane shows this answer.
  inPane: boolean;
  onSeeOutputs: () => void;
}) {
  const [open, setOpen] = useState(false);
  // Decided once: a click on a step doesn't change it, so that the steps stay where they are.
  const [leftOut] = useState(inPane);
  const { parts, complete } = answer;

  if (leftOut || (parts.length === 0 && complete)) return null;

  const first = firstLines(parts);
  const cutRows = rowsOfCutTable(parts, first);
  const rows = parts.reduce(
    (most, part) =>
      part.kind === "table" ? Math.max(most, part.rows.length) : most,
    0,
  );
  const fits = Math.max(rows, parts.length) <= MAX_ROWS_HERE;
  return (
    <section aria-label="Result" className="flex flex-col gap-1.5 text-sm">
      {(open ? parts : first).map((part, index) => (
        <AnswerPart key={index} part={part} />
      ))}
      <div className="flex gap-4 pt-0.5 empty:hidden">
        {first !== parts && fits ? (
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen(!open)}
            className={linkClassName}
          >
            {open ? "Show less" : cutRows ? `Show all ${cutRows}` : "Show more"}
          </button>
        ) : null}
        {complete && fits ? null : (
          <button
            type="button"
            onClick={onSeeOutputs}
            className={linkClassName}
          >
            See the whole result
          </button>
        )}
      </div>
    </section>
  );
}
