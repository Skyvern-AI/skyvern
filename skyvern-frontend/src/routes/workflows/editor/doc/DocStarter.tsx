import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { CheckIcon, Cross2Icon, ReloadIcon } from "@radix-ui/react-icons";
import { Button } from "@/components/ui/button";
import { registerBufferedEditorFlusher } from "@/hooks/useDeferredLockedEdit";
import { useDeferredTitleEdit } from "@/routes/workflows/hooks/useDeferredTitleEdit";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import { cn } from "@/util/utils";
import { TIPS, docTipIndex, type DocStarterProgress } from "./docStarterTips";
import { docStarterDone } from "./useDocStarter";

export const DOC_ADD_STEP_HINT = "Type / to add an agent step.";

export const DOC_TITLE_PLACEHOLDER = "Untitled agent";

/** The agent's name as the Doc's title, edited in place; a placeholder name shows as empty. */
export function DocTitle({ editable }: { editable: boolean }) {
  const title = useWorkflowTitleStore((s) => s.title);
  const unnamed = useWorkflowTitleStore((s) => s.isNewTitle());
  const { mutationLocked, onTitleChange } = useDeferredTitleEdit();
  const [draft, setDraft] = useState<string | null>(null);
  const draftRef = useRef<string | null>(null);
  const shown = unnamed ? "" : title;
  const commit = useCallback(() => {
    const next = draftRef.current?.trim();
    draftRef.current = null;
    setDraft(null);
    if (next && next !== title) onTitleChange(next);
  }, [onTitleChange, title]);
  const drafting = draft !== null;
  // A save while the name is being typed takes the typed name with it.
  useLayoutEffect(() => {
    if (!drafting) return;
    return registerBufferedEditorFlusher(commit);
  }, [drafting, commit]);
  const boxRef = useRef<HTMLTextAreaElement | null>(null);
  const value = draft ?? shown;
  // A rows=1 textarea grown to its content, so a long name wraps instead of scrolling out of view.
  const fitHeight = useCallback(() => {
    const box = boxRef.current;
    if (!box) return;
    box.style.height = "auto";
    if (box.scrollHeight > 0) box.style.height = `${box.scrollHeight}px`;
  }, []);
  useLayoutEffect(fitHeight, [fitHeight, value]);
  useEffect(() => {
    const box = boxRef.current;
    if (!box || typeof ResizeObserver === "undefined") return;
    let width = box.clientWidth;
    const observer = new ResizeObserver(() => {
      if (box.clientWidth === width) return;
      width = box.clientWidth;
      fitHeight();
    });
    observer.observe(box);
    return () => observer.disconnect();
  }, [fitHeight]);
  return (
    <h1 className="text-3xl font-semibold tracking-tight">
      <textarea
        ref={boxRef}
        rows={1}
        aria-label="Agent name"
        placeholder={DOC_TITLE_PLACEHOLDER}
        readOnly={!editable || mutationLocked}
        value={value}
        onChange={(event) => {
          // A name is one line: pasted line breaks become spaces.
          const next = event.currentTarget.value.replace(/[\r\n]+/g, " ");
          draftRef.current = next;
          setDraft(next);
        }}
        onBlur={commit}
        onKeyDown={(event) => {
          // An input method's Enter or Escape confirms or cancels its candidate, not the name.
          if (event.nativeEvent.isComposing || event.keyCode === 229) return;
          if (event.key === "Enter") {
            event.preventDefault();
            event.currentTarget.blur();
          }
          if (event.key === "Escape") {
            event.stopPropagation();
            draftRef.current = null;
            setDraft(null);
            event.currentTarget.blur();
          }
        }}
        className="block w-full resize-none overflow-hidden break-words bg-transparent text-foreground outline-none placeholder:text-muted-foreground"
      />
    </h1>
  );
}

const startRowClass =
  "flex min-w-0 w-full max-w-full items-center gap-2.5 rounded-md px-2 py-1.5 text-left text-sm text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring";

/** One of the empty Doc's starting actions; `trailing` sits in the row after the label. */
export function DocStartRow({
  icon,
  label,
  onClick,
  trailing,
  busy = false,
  disabled = false,
}: {
  icon: ReactNode;
  label: string;
  onClick: () => void;
  trailing?: ReactNode;
  busy?: boolean;
  disabled?: boolean;
}) {
  const content = (
    <>
      {icon}
      {label}
      {busy ? (
        <ReloadIcon className="size-3 animate-spin" aria-hidden="true" />
      ) : null}
    </>
  );
  if (!trailing)
    return (
      <button
        type="button"
        data-doc-start-action
        onClick={onClick}
        disabled={busy || disabled}
        aria-busy={busy}
        className={cn(startRowClass, busy && "disabled:cursor-progress")}
      >
        {content}
      </button>
    );
  return (
    <div
      data-doc-start-action
      className={cn(
        startRowClass,
        "flex-wrap gap-y-1.5 focus-within:text-foreground",
      )}
    >
      <button
        type="button"
        onClick={onClick}
        disabled={busy || disabled}
        aria-busy={busy}
        className={cn(
          "inline-flex items-center gap-2.5 rounded outline-none focus-visible:ring-2 focus-visible:ring-ring",
          busy && "disabled:cursor-progress",
        )}
      >
        {content}
      </button>
      {trailing}
    </div>
  );
}

export const DOC_EMBER_NUDGE = {
  tip: "copilot",
  text: "Starting a new agent? Ember can build it from a description of the task. The Doc is best for reading and fixing an agent.",
  // Ember is already on screen beside the Doc, so the note points at it instead of offering to open it.
  textBeside:
    "Starting a new agent? Ember, next to this page, can build it from a description of the task. The Doc is best for reading and fixing an agent.",
  action: "Try Ember",
  dismiss: "Dismiss",
} as const;

/** A suggestion to build with Ember, for a Doc that is empty or nearly so; the Doc stays usable around it. */
export function DocEmberNudge({
  onTry,
  onDismiss,
}: {
  // Null while Ember is already on screen.
  onTry: (() => void) | null;
  onDismiss: () => void;
}) {
  return (
    <div
      role="note"
      data-doc-ember-nudge
      className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-md border border-border px-3 py-2 text-[13.5px] leading-[1.45]"
    >
      <span className="min-w-0 flex-1">
        {onTry ? DOC_EMBER_NUDGE.text : DOC_EMBER_NUDGE.textBeside}
      </span>
      {onTry && (
        <Button size="sm" variant="outline" className="h-7" onClick={onTry}>
          {DOC_EMBER_NUDGE.action}
        </Button>
      )}
      <button
        type="button"
        aria-label={DOC_EMBER_NUDGE.dismiss}
        onClick={onDismiss}
        className="rounded p-0.5 text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
      >
        <Cross2Icon aria-hidden className="size-3.5" />
      </button>
    </div>
  );
}

export function DocTip({
  progress,
  seen,
  onSeen,
}: {
  progress: DocStarterProgress;
  seen: string[];
  onSeen: (tip: string) => void;
}) {
  const index = docTipIndex(progress, seen);
  const tip = TIPS[index];
  if (!tip) return null;
  return (
    <div
      role="note"
      className="relative mt-3.5 w-[min(290px,100%)] rounded-[9px] bg-foreground px-[13px] pb-[9px] pt-[11px] text-[13.5px] leading-[1.45] text-background shadow-md"
    >
      <span
        aria-hidden
        className="absolute -top-1.5 left-5 size-3 rotate-45 bg-foreground"
      />
      <p className="mb-2">{tip.text}</p>
      <div className="flex items-center justify-between gap-2">
        <span className="opacity-65">
          Tip {index + 1} of {TIPS.length}
        </span>
        <Button
          size="sm"
          variant="outline"
          className="h-auto rounded-md border-current bg-transparent px-2.5 py-[3px] text-[12.5px] font-normal text-background hover:bg-transparent hover:text-background hover:opacity-85"
          onClick={() => onSeen(tip.id)}
        >
          Got it
        </Button>
      </div>
    </div>
  );
}

export function DocGettingStarted({
  progress,
  kept = [],
  onHide,
  folded = false,
  compact = false,
  clearOfPanel = false,
}: {
  // The side panel takes up to 22rem or 36% of the pane on its right; stay left of it.
  clearOfPanel?: boolean;
  // A narrow pane shows a small pill that opens the card, so it never covers the step being edited.
  compact?: boolean;
  progress: DocStarterProgress;
  // Inert pill while a toast needs the corner; it is short-lived, so there is nothing to open.
  folded?: boolean;
  // Items ticked earlier in this agent; they stay ticked when the draft no longer satisfies them.
  kept?: string[];
  onHide: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const asPill = folded || (compact && !expanded);
  const doneIds = [...docStarterDone(progress), ...kept];
  const items: Array<[boolean, string, string]> = [
    [doneIds.includes("step"), "Make a step yourself", "Type / on a line"],
    [
      doneIds.includes("reference"),
      "Use an input or earlier result",
      "Type @ in a sentence",
    ],
    [
      doneIds.includes("nest"),
      "Nest a step",
      "Tab on a line under a loop or If",
    ],
    [doneIds.includes("run"), "Run it", "Run, top right"],
  ];
  const done = items.filter(([d]) => d).length;
  const position = cn(
    "absolute bottom-4 z-40",
    clearOfPanel ? "right-[calc(min(22rem,36%)+1.25rem)]" : "right-5",
  );
  if (asPill) {
    return (
      <button
        type="button"
        aria-label={`Getting started, ${done} of ${items.length} done`}
        disabled={folded}
        onClick={() => setExpanded(true)}
        className={cn(
          position,
          "rounded-full border border-border bg-popover px-3 py-1.5 text-[13px] font-medium text-popover-foreground shadow-md outline-none focus-visible:ring-2 focus-visible:ring-ring",
        )}
      >
        Getting started · {done}/{items.length}
      </button>
    );
  }
  return (
    <aside
      aria-label="Getting started"
      className={cn(
        position,
        "w-[250px] max-w-[calc(100%-2.5rem)] rounded-[10px] border border-border bg-popover px-3 py-2.5 text-[13.5px] text-popover-foreground shadow-md",
      )}
    >
      <div className="flex items-center gap-2">
        <b className="flex-1 text-[13.5px] font-bold">Getting started</b>
        <span className="text-xs text-muted-foreground">
          {done} of {items.length}
        </span>
        <button
          type="button"
          aria-label={compact ? "Collapse checklist" : "Hide checklist"}
          onClick={compact ? () => setExpanded(false) : onHide}
          className="grid size-5 place-items-center rounded text-muted-foreground outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Cross2Icon className="size-3" />
        </button>
      </div>
      <div className="my-2 h-1 rounded-full bg-muted">
        <div
          className="h-1 rounded-full bg-green-600 transition-[width] dark:bg-green-500"
          style={{ width: `${(done / items.length) * 100}%` }}
        />
      </div>
      <ul className="flex flex-col gap-1.5">
        {items.map(([isDone, label, hint]) => (
          <li key={label} className="flex items-start gap-2">
            <span
              aria-hidden
              className={cn(
                "mt-0.5 grid size-3.5 shrink-0 place-items-center rounded-sm border border-muted-foreground/60",
                isDone && "border-green-600 bg-green-600 text-white",
              )}
            >
              {isDone && <CheckIcon className="size-3" />}
            </span>
            <span
              className={cn(
                "text-[13.5px] leading-tight",
                isDone && "text-muted-foreground line-through",
              )}
            >
              <span className="sr-only">{isDone ? "Done: " : "To do: "}</span>
              {label}
              <small className="block text-[11.5px] text-muted-foreground no-underline">
                {hint}
              </small>
            </span>
          </li>
        ))}
      </ul>
    </aside>
  );
}
