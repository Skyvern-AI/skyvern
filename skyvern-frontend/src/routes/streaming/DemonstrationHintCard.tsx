import { Cross2Icon } from "@radix-ui/react-icons";

// A small note drawn over the recorded browser. Its wrapper passes clicks through; only the card
// itself takes them.
export function DemonstrationHintCard({
  title,
  body,
  onDismiss,
}: {
  title: string;
  body: string;
  onDismiss: () => void;
}) {
  return (
    <div
      className="pointer-events-auto flex items-start gap-3 rounded-md border border-slate-700 bg-slate-elevation4 px-3 py-2.5 text-xs text-slate-200 shadow-elevated duration-200 motion-safe:animate-in motion-safe:fade-in"
      // Keys pressed here must not reach the recorded page underneath.
      onKeyDown={(event) => event.stopPropagation()}
      onKeyUp={(event) => event.stopPropagation()}
    >
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium text-foreground">{title}</p>
        <p className="mt-0.5 leading-5 text-foreground/75 dark:text-slate-300">
          {body}
        </p>
      </div>
      <button
        type="button"
        aria-label="Dismiss"
        onClick={onDismiss}
        className="-mr-1 shrink-0 rounded p-0.5 text-muted-foreground transition hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <Cross2Icon className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}
