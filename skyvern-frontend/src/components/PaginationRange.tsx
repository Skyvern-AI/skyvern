import { useEffect } from "react";
import type { ListTotal } from "@/hooks/useListTotal";
import { cn } from "@/util/utils";

const numberFormat = new Intl.NumberFormat("en-US");

type RangeState =
  | { kind: "hidden" }
  | { kind: "mismatch" }
  | { kind: "shown"; label: string };

function getRangeState(
  page: number,
  pageSize: number,
  rowCount: number | undefined,
  total: ListTotal | undefined,
): RangeState {
  if (
    total === undefined ||
    rowCount === undefined ||
    rowCount <= 0 ||
    total.value <= 0 ||
    !Number.isInteger(page) ||
    page < 1 ||
    !Number.isInteger(pageSize) ||
    pageSize < 1
  ) {
    return { kind: "hidden" };
  }
  const start = (page - 1) * pageSize + 1;
  const end = start + rowCount - 1;
  // Rows and total come from separate requests and can disagree after a change.
  if (!total.capped) {
    if (end > total.value) {
      return { kind: "mismatch" };
    }
    if (rowCount < pageSize && end !== total.value) {
      return { kind: "mismatch" };
    }
  }
  // Past the cap, "of 10,000+" would read as fewer rows than the range itself.
  const shownTotal = total.capped ? Math.max(total.value, end) : total.value;
  const of = `${numberFormat.format(shownTotal)}${total.capped ? "+" : ""}`;
  return {
    kind: "shown",
    label: `${numberFormat.format(start)}–${numberFormat.format(end)} of ${of}`,
  };
}

type Props = {
  page: number;
  pageSize: number;
  // Rows the server returned for this page; undefined while they are loading or stale.
  rowCount: number | undefined;
  total: ListTotal | undefined;
  onMismatch?: () => void;
  className?: string;
};

function PaginationRange({
  page,
  pageSize,
  rowCount,
  total,
  onMismatch,
  className = "text-muted-foreground",
}: Props) {
  const state = getRangeState(page, pageSize, rowCount, total);
  const mismatch = state.kind === "mismatch";

  useEffect(() => {
    if (mismatch) {
      onMismatch?.();
    }
    // Refetch once per disagreeing combination, not on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mismatch, page, pageSize, rowCount, total]);

  if (state.kind !== "shown") {
    return null;
  }
  return (
    <span
      className={cn(
        "whitespace-nowrap text-sm tabular-nums sm:mt-2 sm:block sm:text-center md:absolute md:right-3 md:top-1/2 md:mt-0 md:-translate-y-1/2",
        className,
      )}
    >
      {state.label}
    </span>
  );
}

export { PaginationRange };
