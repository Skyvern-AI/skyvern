import type { ReactNode } from "react";
import { Cross2Icon } from "@radix-ui/react-icons";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/util/utils";
import { paletteDotClass } from "../../types/tagColors";

type Props = {
  // null = a standalone label (no group).
  tagKey: string | null;
  value: string;
  description?: string | null;
  // Palette color name for grouped tags; it colours the dot only. Standalone labels
  // and names outside the curated palette get the default dot.
  color?: string | null;
  onRemove?: () => void;
  className?: string;
};

const DEFAULT_DOT = "bg-slate-400";

function hoverContent(
  tagKey: string | null,
  value: string,
  description: string | null | undefined,
): ReactNode {
  if (tagKey === null && !description) {
    return null;
  }
  return (
    <>
      {tagKey !== null ? (
        <div className="text-xs text-muted-foreground">{tagKey}</div>
      ) : null}
      <div className="text-xs">{value}</div>
      {description ? (
        <div className="mt-1 text-xs text-muted-foreground">{description}</div>
      ) : null}
    </>
  );
}

// A span so it can be a Radix TooltipTrigger `asChild` target.
function TagChip({
  tagKey,
  value,
  description,
  color,
  onRemove,
  className,
}: Props) {
  // Last line of defense against payload shape skew: a non-string child here
  // is React error #31, which unmounts the route through the error boundary.
  if (
    typeof value !== "string" ||
    (tagKey !== null && typeof tagKey !== "string")
  ) {
    console.warn("[tags] skipping tag chip with a non-string key or value");
    return null;
  }
  const grouped = tagKey !== null;
  const label = grouped ? `${tagKey}: ${value}` : value;
  const dotClass = (grouped && paletteDotClass(color)) || DEFAULT_DOT;
  const chip = (
    <span
      className={cn(
        "inline-flex min-w-0 max-w-full items-center whitespace-nowrap border-0 bg-slate-500/10 py-0 font-normal text-tertiary-foreground",
        className,
        // After className so row-density overrides can't change the chip's height or padding.
        "h-5 gap-1.5 rounded-md px-1.5 text-xs leading-5",
      )}
    >
      <span
        aria-hidden="true"
        className={cn("h-1.5 w-1.5 shrink-0 rounded-full", dotClass)}
      />
      {grouped ? <span className="sr-only">{tagKey}: </span> : null}
      <span className="truncate">{value}</span>
      {onRemove ? (
        <button
          type="button"
          aria-label={`Remove ${label}`}
          className="-mr-0.5 shrink-0 rounded-sm opacity-60 hover:opacity-100"
          onClick={(event) => {
            event.stopPropagation();
            onRemove();
          }}
        >
          <Cross2Icon className="h-3 w-3" />
        </button>
      ) : null}
    </span>
  );

  const hover = hoverContent(tagKey, value, description);
  if (!hover) {
    return chip;
  }

  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>{chip}</TooltipTrigger>
        <TooltipContent className="max-w-xs break-words">
          {hover}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export { TagChip };
