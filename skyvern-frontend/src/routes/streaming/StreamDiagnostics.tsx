import type { ReactNode } from "react";
import { CheckCircledIcon, InfoCircledIcon } from "@radix-ui/react-icons";
import { cn } from "@/util/utils";
import { AnimatedWave } from "@/components/AnimatedWave";
import { RotateThrough } from "@/components/RotateThrough";

type StreamDiagnostic = {
  title: string;
  detail?: string;
  hint?: string;
  // When true, the panel shows the whimsical "still working on it" animation.
  pending?: boolean;
  // Success is the only state that earns colour here; everything else keeps the
  // neutral informational treatment.
  tone?: "success";
};

const WHIMSICAL_LOADING_MESSAGES = [
  "Hm, still working on it...",
  "Hang tight, we're almost there...",
  "Reticulating splines...",
  "Backpropagating...",
  "Attention is all I need...",
  "Warming up the pixels...",
  "Consulting the manual...",
  "Teaching the browser some manners...",
  "Looking for the bat phone...",
  "Negotiating with the tubes...",
  "Where's Shu?...",
];

const WHIMSICAL_SPARKLE = "‧₊˚ ⋅ ✦ ✨ ✦ ⋅ ˚₊‧";

const STREAM_STARTING_DIAGNOSTIC: StreamDiagnostic = {
  title: "Waking up the browser stream",
  detail: "Opening the stream and waiting for the first frame...",
  pending: true,
};

const STREAM_ERROR_DIAGNOSTIC: StreamDiagnostic = {
  title: "The stream hit a snag",
  detail: "The connection ran into a network or server error.",
};

const EXTERNAL_BROWSER_DIAGNOSTIC: StreamDiagnostic = {
  title: "Live view is not available for a registered external browser.",
};

const SCREENSHOT_PANEL_CLASS = "bg-slate-elevation1 text-slate-300";

function StreamStatusPanel({
  diagnostic,
  children,
  footer,
  className,
}: {
  diagnostic: StreamDiagnostic;
  children?: ReactNode;
  /** Interactive content shown under the status, outside its live region. */
  footer?: ReactNode;
  className?: string;
}) {
  const isSuccess = diagnostic.tone === "success";
  const status = (
    <div
      role={footer ? "status" : undefined}
      aria-live={footer ? "polite" : undefined}
      className="flex max-w-md flex-col gap-2 text-sm"
    >
      <div className="flex items-center gap-2 font-medium text-neutral-900 dark:text-slate-100">
        {isSuccess ? (
          <CheckCircledIcon className="h-4 w-4 flex-shrink-0 text-success" />
        ) : (
          <InfoCircledIcon className="h-4 w-4 flex-shrink-0 text-neutral-500 dark:text-slate-400" />
        )}
        <span>{diagnostic.title}</span>
      </div>
      {diagnostic.detail && (
        <div className="text-neutral-600 dark:text-slate-400">
          {diagnostic.detail}
        </div>
      )}
      {diagnostic.hint && (
        <div className="text-xs text-neutral-500 dark:text-slate-500">
          {diagnostic.hint}
        </div>
      )}
      {diagnostic.pending && (
        // Decorative and on a 7s rotation: inside the live region it would
        // interrupt a screen reader again every time it cycles.
        <div
          aria-hidden="true"
          className="mt-1 flex flex-col gap-1 text-neutral-600 dark:text-slate-400"
        >
          <RotateThrough interval={7 * 1000}>
            {WHIMSICAL_LOADING_MESSAGES.map((message) => (
              <span key={message}>{message}</span>
            ))}
          </RotateThrough>
          <AnimatedWave text={WHIMSICAL_SPARKLE} />
        </div>
      )}
      {children}
    </div>
  );
  const panelClassName = cn(
    "flex h-full w-full rounded-md bg-white p-6 text-neutral-600 dark:bg-slate-900 dark:text-slate-300",
    isSuccess && "border border-success/30",
    className,
  );
  if (footer) {
    // m-auto centers the column while still letting a tall footer scroll from the top.
    return (
      <div className={cn(panelClassName, "overflow-y-auto")}>
        <div className="m-auto flex w-full max-w-md flex-col">
          {status}
          {footer}
        </div>
      </div>
    );
  }
  return (
    <div
      role="status"
      aria-live="polite"
      className={cn(panelClassName, "items-center justify-center")}
    >
      {status}
    </div>
  );
}

export {
  EXTERNAL_BROWSER_DIAGNOSTIC,
  SCREENSHOT_PANEL_CLASS,
  STREAM_ERROR_DIAGNOSTIC,
  STREAM_STARTING_DIAGNOSTIC,
  StreamStatusPanel,
};
export type { StreamDiagnostic };
