import { useLayoutEffect, useRef, useState } from "react";

import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { cn } from "@/util/utils";

export const DOC_CHIP =
  "inline-flex h-[21px] shrink-0 items-center whitespace-nowrap rounded bg-slate-500/15 px-1.5 text-[12.5px] leading-none text-foreground/80";

const GAP = 4;
const PLUS_WIDTH = 34;

/** One row of chips that never wraps: as the row narrows it shows fewer chips and a "+N" in the same style, which
 * lists the rest on hover, click or tap. */
export function DocChipRow({
  items,
  className,
  focusable = false,
}: {
  items: readonly string[];
  className?: string;
  // The "+N" takes keyboard focus itself; leave it off inside a control that already names every item.
  focusable?: boolean;
}) {
  const rowRef = useRef<HTMLSpanElement>(null);
  const measureRef = useRef<HTMLSpanElement>(null);
  const [fit, setFit] = useState(items.length);
  const [open, setOpen] = useState(false);
  // Opened by a click, tap or key, the list stays until Escape or a press outside; hover alone closes on leave.
  const [pinned, setPinned] = useState(false);
  const pin = () => {
    setPinned(true);
    setOpen(true);
  };
  const leave = () => {
    if (!pinned) setOpen(false);
  };
  const signature = items.join("|");
  useLayoutEffect(() => {
    const row = rowRef.current;
    const measure = measureRef.current;
    if (!row || !measure) return;
    const place = () => {
      const width = row.clientWidth;
      // A row with no layout yet (hidden, or no layout engine) shows every chip.
      if (!width) {
        setFit(measure.children.length);
        return;
      }
      const widths = [...measure.children].map(
        (child) => (child as HTMLElement).offsetWidth,
      );
      let used = 0;
      let count = 0;
      for (let i = 0; i < widths.length; i++) {
        const next = used + (i ? GAP : 0) + widths[i]!;
        const rest = widths.length - (i + 1);
        if (next + (rest ? GAP + PLUS_WIDTH : 0) > width) break;
        used = next;
        count = i + 1;
      }
      setFit(count);
    };
    place();
    // Chips measured before the web font arrives are too narrow.
    let live = true;
    void document.fonts?.ready.then(() => live && place());
    if (typeof ResizeObserver === "undefined")
      return () => {
        live = false;
      };
    const observer = new ResizeObserver(place);
    observer.observe(row);
    return () => {
      live = false;
      observer.disconnect();
    };
  }, [signature]);
  const hidden = items.slice(fit);
  return (
    <span
      ref={rowRef}
      className={cn(
        "relative flex min-w-0 flex-1 flex-nowrap items-center gap-1 overflow-hidden",
        className,
      )}
    >
      <span
        ref={measureRef}
        aria-hidden
        className="pointer-events-none invisible absolute left-0 top-0 flex gap-1"
      >
        {items.map((item, i) => (
          <span key={`${item}-${i}`} className={DOC_CHIP}>
            {item}
          </span>
        ))}
      </span>
      {items.slice(0, fit).map((item, i) => (
        <span key={`${item}-${i}`} className={DOC_CHIP}>
          {item}
        </span>
      ))}
      {hidden.length > 0 && (
        <Popover
          open={open}
          onOpenChange={(next) => {
            setOpen(next);
            if (!next) setPinned(false);
          }}
        >
          <PopoverTrigger asChild>
            <span
              aria-label={`${hidden.length} more: ${hidden.join(", ")}`}
              role={focusable ? "button" : undefined}
              tabIndex={focusable ? 0 : undefined}
              onMouseEnter={() => setOpen(true)}
              onMouseLeave={leave}
              // The row may sit inside a button; the "+N" only lists the rest. Radix's own toggle is skipped so a
              // click after hovering keeps the list open.
              onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
                pin();
              }}
              onKeyDown={(event) => {
                if (!focusable || (event.key !== "Enter" && event.key !== " "))
                  return;
                event.preventDefault();
                event.stopPropagation();
                pin();
              }}
              onPointerDown={(event) => event.stopPropagation()}
              className={cn(
                DOC_CHIP,
                "text-muted-foreground",
                focusable &&
                  "outline-none focus-visible:ring-2 focus-visible:ring-ring",
              )}
            >
              +{hidden.length}
            </span>
          </PopoverTrigger>
          <PopoverContent
            align="start"
            collisionPadding={16}
            className="flex w-auto max-w-72 flex-wrap gap-1 border-0 bg-slate-elevation3 p-2 shadow-xl"
            onMouseEnter={() => setOpen(true)}
            onMouseLeave={leave}
            // Opened by hover, it never takes focus from the line being typed in.
            onOpenAutoFocus={(event) => event.preventDefault()}
            onCloseAutoFocus={(event) => event.preventDefault()}
            onClick={(event) => event.stopPropagation()}
            onPointerDown={(event) => event.stopPropagation()}
          >
            {hidden.map((item, i) => (
              <span key={`${item}-${i}`} className={DOC_CHIP}>
                {item}
              </span>
            ))}
          </PopoverContent>
        </Popover>
      )}
    </span>
  );
}
