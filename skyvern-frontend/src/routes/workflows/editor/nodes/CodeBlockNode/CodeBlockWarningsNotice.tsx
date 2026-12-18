import { ExclamationTriangleIcon } from "@radix-ui/react-icons";

import { cn } from "@/util/utils";

import type { CodeBlockWarning } from "./useCodeBlockWarnings";

/** A notice, never a block: the save and the run go ahead whatever it says. */
export function CodeBlockWarningsNotice({
  warnings,
  label,
  className,
}: {
  warnings: readonly CodeBlockWarning[];
  // Names the block on each line, for a list that covers more than one block.
  label?: (blockLabel: string) => string;
  className?: string;
}) {
  if (warnings.length === 0) return null;
  return (
    <div
      role="note"
      data-testid="code-block-warnings"
      className={cn(
        "space-y-1 rounded-md border border-amber-500/40 bg-amber-500/10 p-2 text-xs",
        className,
      )}
    >
      <p className="flex items-center gap-1.5 font-medium text-foreground">
        <ExclamationTriangleIcon className="h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
        Sensitive code
      </p>
      {warnings.map((warning, index) => (
        <p
          key={index}
          className="text-muted-foreground [overflow-wrap:anywhere]"
        >
          {label ? (
            <span className="font-medium text-foreground">
              {label(warning.label)}:{" "}
            </span>
          ) : null}
          {warning.message}
        </p>
      ))}
    </div>
  );
}
