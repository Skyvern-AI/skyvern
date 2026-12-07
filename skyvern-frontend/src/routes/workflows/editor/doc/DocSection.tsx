import { useId, type ReactNode } from "react";
import { ChevronDownIcon, ChevronRightIcon } from "@radix-ui/react-icons";
import { cn } from "@/util/utils";

export function DocSection({
  title,
  open,
  onOpenChange,
  summary,
  summaryNote,
  actions,
  className,
  children,
}: {
  title: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  summary: string;
  summaryNote?: string;
  actions?: ReactNode;
  className?: string;
  children: ReactNode;
}) {
  const id = useId();
  const Chevron = open ? ChevronDownIcon : ChevronRightIcon;
  return (
    <section aria-labelledby={`${id}-title`} className={className}>
      <div
        className={cn(
          "flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1",
          open && "mb-1.5",
        )}
      >
        <h2 className="shrink-0">
          <button
            id={`${id}-title`}
            type="button"
            aria-expanded={open}
            aria-controls={`${id}-body`}
            onClick={() => onOpenChange(!open)}
            className="inline-flex min-h-8 items-center gap-2 rounded-md pr-1.5 text-xs font-semibold uppercase tracking-[.06em] text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Chevron className="size-3.5" aria-hidden />
            {title}
          </button>
        </h2>
        {!open && (
          <span
            title={[summary, summaryNote].filter(Boolean).join(" · ")}
            // Room for the whole note plus a few characters of the summary, so the row wraps before they collide.
            style={{
              minWidth: `min(${Math.min(summary.length, 12) + 1 + (summaryNote ? summaryNote.length + 1 : 0)}ch, 100%)`,
            }}
            className="flex flex-1 basis-0 gap-1 text-[13px] text-muted-foreground"
          >
            <span className="min-w-0 truncate">{summary}</span>
            {summaryNote ? (
              <span className="shrink-0 whitespace-nowrap">
                {summary ? "· " : ""}
                {summaryNote}
              </span>
            ) : null}
          </span>
        )}
        {actions ? (
          <div className="ml-auto max-w-full shrink-0">{actions}</div>
        ) : null}
      </div>
      {/* Hidden, not unmounted, so a step's editing state survives a fold. */}
      <div id={`${id}-body`} hidden={!open}>
        {children}
      </div>
    </section>
  );
}
