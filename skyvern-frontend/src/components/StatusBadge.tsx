import { type ReactNode } from "react";

import { Status } from "@/api/types";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/util/utils";

import {
  iconForStatus,
  variantForStatus,
  type StatusVariant,
} from "./statusVisuals";
import { Badge } from "./ui/badge";

type PillTone =
  | "success"
  | "danger"
  | "terminated"
  | "running"
  | "queued"
  | "neutral";

const toneToVariant: Record<PillTone, StatusVariant> = {
  success: "success",
  danger: "destructive",
  terminated: "terminated",
  running: "warning",
  queued: "warning",
  neutral: "secondary",
};

type PillProps = {
  tone: PillTone;
  className?: string;
  children: ReactNode;
};

function Pill({ tone, className, children }: PillProps) {
  return (
    <Badge variant={toneToVariant[tone]} className={className}>
      {children}
    </Badge>
  );
}

const chipFill: Record<StatusVariant, string> = {
  success: "bg-badge-success",
  warning: "bg-badge-warning",
  destructive: "bg-badge-destructive",
  terminated: "bg-badge-terminated",
  secondary: "bg-badge-neutral",
};

function statusLabel(status: Status | "pending"): string {
  const text = status === "timed_out" ? "timed out" : status;
  return text.charAt(0).toUpperCase() + text.slice(1);
}

const allStatusLabels = [...Object.values(Status), "pending" as const].map(
  statusLabel,
);

type Props = {
  className?: string;
  status: Status | "pending";
  // By default the label is sr-only below md (compact pill in dense tables);
  // set this where the label must stay visible at every width, e.g. a tab chip.
  alwaysShowLabel?: boolean;
  // Collapse to icon-only under container width pressure instead of the viewport
  // md: breakpoint — for independently-resizable panes. Requires an ancestor
  // declaring the `status` container (`[container-type:inline-size]
  // [container-name:status]`).
  collapsible?: boolean;
};

function StatusBadge({
  className,
  status,
  alwaysShowLabel = false,
  collapsible = false,
}: Props) {
  const statusText = statusLabel(status);
  const labelVisibility = alwaysShowLabel
    ? undefined
    : collapsible
      ? "sr-only [@container_status_(min-width:384px)]:not-sr-only"
      : "sr-only md:not-sr-only";
  const padding = alwaysShowLabel
    ? "px-2.5"
    : collapsible
      ? "px-1.5 [@container_status_(min-width:384px)]:px-2.5"
      : "px-1.5 md:px-2.5";

  const badge = (
    <div
      className={cn(
        "inline-flex w-fit shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md border-y border-transparent py-1 text-xs font-medium leading-4 text-foreground forced-colors:border-x",
        padding,
        chipFill[variantForStatus(status)],
        className,
      )}
      // The collapsible variant surfaces the label via the tooltip below and
      // drops the native title to avoid showing two tooltips at once. role=img
      // guarantees the aria-label is announced when the badge collapses to the
      // icon (a bare div computes to role=generic, which AT may prune).
      title={collapsible ? undefined : statusText}
      role={collapsible ? "img" : undefined}
      aria-label={collapsible ? statusText : undefined}
    >
      {iconForStatus(status)}
      {!collapsible ? (
        // Every label sits invisibly in the same grid cell, so chips stacked in
        // a column share the widest label's width. Collapsible chips hug theirs.
        <span className={cn("grid text-left", labelVisibility)}>
          <span className="col-start-1 row-start-1">{statusText}</span>
          {allStatusLabels.map((label) => (
            <span
              key={label}
              aria-hidden
              className="invisible col-start-1 row-start-1"
            >
              {label}
            </span>
          ))}
        </span>
      ) : (
        <span className={labelVisibility}>{statusText}</span>
      )}
    </div>
  );

  if (!collapsible) {
    return badge;
  }

  // Self-contained provider so a non-studio consumer can't crash (Tooltip.Root
  // throws without one). tabIndex makes the trigger keyboard-focusable so the
  // label is reachable on focus, not hover only (WCAG 1.4.13).
  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            tabIndex={0}
            className="inline-flex shrink-0 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
          >
            {badge}
          </span>
        </TooltipTrigger>
        <TooltipContent side="bottom">{statusText}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export { StatusBadge, Pill };
export type { PillTone };
