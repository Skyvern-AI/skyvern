import { type ReactNode, useLayoutEffect, useMemo, useRef } from "react";
import { CopyButton } from "@/components/CopyButton";
import { cn, isRecord } from "@/util/utils";
import { humanizeKey } from "../../editor/panels/workflowReviewDiff";
import {
  isTruncationMarker,
  keptFields,
  keptItems,
} from "../../workflowRun/responseValueCaps";
import { isEmptyRunValue, runValueText } from "../runProjections";
import { AMOUNT, counted, jsonOf, shown, tableOf } from "./blockResult";
import { CutNote, ListEnd } from "./resultRows";
import { useDrawnRows } from "./useDrawnRows";
import { RunDataEntry } from "./RunDataTable";

const COPY =
  "size-7 shrink-0 text-muted-foreground hover:text-foreground max-md:size-10";
const LABEL = "break-words text-xs text-muted-foreground max-md:text-[13px]";

function display(value: unknown): string {
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (isEmptyRunValue(value)) return "—";
  if (typeof value === "object" && !isTruncationMarker(value))
    return jsonOf(value);
  return runValueText(shown(value)) ?? "—";
}

function Field({
  label,
  text,
  nested,
  long,
}: {
  label: string;
  text: string;
  nested: boolean;
  long?: boolean;
}) {
  return (
    <div
      className={cn("min-w-0 shrink-0 space-y-1", !long && "overflow-x-auto")}
    >
      {label ? <div className={LABEL}>{label}</div> : null}
      <div
        data-short-value={long ? undefined : ""}
        className={cn(
          "flex gap-1.5",
          long ? "items-start" : "w-max items-center",
        )}
      >
        <div
          className={cn(
            long
              ? [
                  "min-w-0 whitespace-pre-wrap break-words",
                  nested ? "text-sm" : "text-base",
                ]
              : [
                  "whitespace-pre font-semibold tabular-nums",
                  nested ? "text-xl" : "text-2xl",
                ],
          )}
        >
          {text}
        </div>
        <CopyButton
          value={text}
          ariaLabel={`Copy ${label || "value"}`}
          className={cn(COPY, long && "max-md:-my-1.5")}
        />
      </div>
    </div>
  );
}

function tabSeparated(row: string[]) {
  return row
    .map((cell) =>
      /[\t\r\n"]/.test(cell) ? `"${cell.split('"').join('""')}"` : cell,
    )
    .join("\t");
}

function ResultList({ label, list }: { label: string; list: unknown[] }) {
  const { items, total } = keptItems(list);
  const { limit, drawMore } = useDrawnRows();
  if (items.length && items.every(isRecord))
    return <ResultTable label={label} items={items} total={total} />;
  return (
    <section className="min-w-0 shrink-0 space-y-3">
      {label ? (
        <h3 className="break-words text-base font-medium">{label}</h3>
      ) : null}
      {items.slice(0, limit).map((item, index) => (
        <Field key={index} label="" text={display(item)} nested long />
      ))}
      {items.length > limit ? (
        <ListEnd key={limit} onReached={drawMore} />
      ) : (
        <CutNote shown={items.length} total={total} />
      )}
    </section>
  );
}

// The text of a larger table would hold up the page while it is built.
const MAX_COPIED_CELLS = 200_000;

function ResultTable({
  label,
  items,
  total,
}: {
  label: string;
  items: Array<Record<string, unknown>>;
  total: number;
}) {
  const table = useMemo(() => {
    const records = tableOf(items, total);
    if (records.columns.length) return records;
    return {
      columns: ["value"],
      rowAt: (i: number) => [items[i]],
      rowCount: items.length,
      total,
    };
  }, [items, total]);
  const { columns, rowAt, rowCount } = table;
  const { limit, drawMore } = useDrawnRows(columns.length);
  const headers = columns.map(humanizeKey);
  const rows = Array.from({ length: Math.min(rowCount, limit) }, (_, i) =>
    rowAt(i).map(display),
  );
  const numeric = columns.map((_, index) =>
    rows.some((row) => AMOUNT.test(row[index] ?? "")),
  );
  const copy = () => {
    const lines = [tabSeparated(headers)];
    for (let i = 0; i < rowCount; i++) {
      const cells = rowAt(i);
      lines.push(
        tabSeparated(
          columns.map((_, j) => {
            const cell = cells[j];
            return isEmptyRunValue(cell) ? "" : display(cell);
          }),
        ),
      );
    }
    return lines.join("\n");
  };
  return (
    <section className="min-w-0 shrink-0 space-y-2">
      <div className="flex items-center gap-2">
        {label ? (
          <h3 className="min-w-0 break-words text-base font-medium">{label}</h3>
        ) : null}
        <span className="shrink-0 text-xs tabular-nums text-muted-foreground max-md:text-[13px]">
          {counted(total, "row")}
        </span>
        {rowCount * columns.length <= MAX_COPIED_CELLS ? (
          <CopyButton
            value={copy}
            ariaLabel={`Copy ${label || "table"}`}
            className={cn(COPY, "max-md:-my-1.5")}
          />
        ) : null}
      </div>
      <div
        className="overflow-x-auto [container-type:inline-size]"
        tabIndex={0}
        role="region"
        aria-label={label || "Results"}
      >
        <table className="w-full text-left text-sm">
          <thead>
            <tr>
              {headers.map((header, i) => (
                <th
                  key={i}
                  scope="col"
                  className={cn(
                    "whitespace-nowrap px-3 py-2 text-xs font-normal text-muted-foreground first:pl-0 last:pr-0 max-md:text-[13px]",
                    numeric[i] && "text-right",
                  )}
                >
                  {header}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="text-foreground">
            {rows.map((row, i) => (
              <tr
                key={i}
                className="border-t border-border [&:last-child>td]:pb-0"
              >
                {columns.map((_, j) => {
                  const cell = row[j] ?? "—";
                  const spaced = /\s/.test(cell);
                  return (
                    <td
                      key={j}
                      className={cn(
                        "max-w-xs whitespace-pre-wrap break-words px-3 py-3 align-top first:pl-0 first:font-medium last:pr-0",
                        !spaced && cell.length <= 32 && "whitespace-nowrap",
                        spaced &&
                          cell.length > 16 &&
                          "[@container_(max-width:640px)]:min-w-[160px]",
                        AMOUNT.test(cell) &&
                          "whitespace-nowrap text-right tabular-nums",
                      )}
                    >
                      {cell}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {rowCount > limit ? (
        <ListEnd key={limit} onReached={drawMore} />
      ) : (
        <CutNote shown={rowCount} total={total} />
      )}
    </section>
  );
}

// Measure the rendered pairs so every group shares a column width, even after a font change.
function useResultColumns(record: Record<string, unknown>, nested: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const root = ref.current;
    if (nested || !root) return;
    const grids = Array.from(
      root.querySelectorAll<HTMLElement>("[data-result-grid]"),
    );
    const pairs = Array.from(
      root.querySelectorAll<HTMLElement>("[data-short-value]"),
    );
    const first = grids[0];
    if (!first) return;
    const maxColumns = Math.min(
      3,
      Math.max(...grids.map((grid) => grid.childElementCount)),
    );
    const measure = () => {
      const gap = parseFloat(getComputedStyle(first).columnGap);
      const width = first.getBoundingClientRect().width;
      const widest = Math.max(
        ...pairs.map((pair) => pair.getBoundingClientRect().width),
      );
      let columns = maxColumns;
      while (columns > 1 && columns * widest + (columns - 1) * gap > width)
        columns--;
      root.style.setProperty("--result-columns", String(columns));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(first);
    pairs.forEach((pair) => observer.observe(pair));
    return () => observer.disconnect();
  }, [record, nested]);
  return ref;
}

function Fields({
  record,
  nested = false,
}: {
  record: Record<string, unknown>;
  nested?: boolean;
}) {
  const ref = useResultColumns(record, nested);
  const { entries, total } = keptFields(record);
  const short: Array<ReactNode> = [];
  const long: Array<ReactNode> = [];
  const groups: Array<ReactNode> = [];
  const tables: Array<ReactNode> = [];
  for (const [key, value] of entries) {
    const label = humanizeKey(key);
    if (Array.isArray(value) && value.length) {
      tables.push(<ResultList key={key} label={label} list={value} />);
    } else if (
      isRecord(value) &&
      !isTruncationMarker(value) &&
      !isEmptyRunValue(value)
    ) {
      groups.push(
        nested ? (
          <RunDataEntry key={key} label={key} value={value} stacked />
        ) : (
          <section key={key} className="space-y-3">
            <h3 className="break-words text-base font-medium">{label}</h3>
            <Fields record={value} nested />
          </section>
        ),
      );
    } else {
      const text = display(value);
      const wide = text.length > 40 || text.includes("\n");
      (wide ? long : short).push(
        <Field
          key={key}
          label={label}
          text={text}
          nested={nested}
          long={wide}
        />,
      );
    }
  }
  return (
    <div ref={ref} className="min-w-0 shrink-0 space-y-7">
      {short.length ? (
        <div
          data-result-grid=""
          className="grid grid-cols-[repeat(var(--result-columns,1),minmax(0,1fr))] gap-x-4 gap-y-5"
        >
          {short}
        </div>
      ) : null}
      {long}
      {groups}
      {tables}
      <CutNote shown={entries.length} total={total} />
    </div>
  );
}

export function LargeResult({ value }: { value: unknown }) {
  if (isEmptyRunValue(value)) return null;
  if (Array.isArray(value)) return <ResultList label="" list={value} />;
  if (isRecord(value) && !isTruncationMarker(value))
    return <Fields record={value} />;
  const text = display(value);
  return (
    <Field
      label=""
      text={text}
      nested={false}
      long={text.length > 40 || text.includes("\n")}
    />
  );
}
