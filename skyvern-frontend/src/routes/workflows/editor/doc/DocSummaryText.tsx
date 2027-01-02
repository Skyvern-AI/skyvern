import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { Pencil1Icon } from "@radix-ui/react-icons";

import { registerBufferedEditorFlusher } from "@/hooks/useDeferredLockedEdit";
import { useDeferredDescriptionEdit } from "@/routes/workflows/hooks/useDeferredDescriptionEdit";
import { cn } from "@/util/utils";

import { DocText } from "./DocText";

const PROMPT = "Write a summary…";

/** The Summary card. Click it to write or change the agent's summary; leaving the field saves it as the agent's
 * description. Empty, it keeps its fill and invites writing. */
export function DocSummaryCard({
  value,
  editable,
  className,
  onActivate,
}: {
  value: string | null;
  editable: boolean;
  className?: string;
  onActivate?: () => void;
}) {
  const { mutationLocked, onDescriptionChange } = useDeferredDescriptionEdit();
  const [draft, setDraft] = useState<string | null>(null);
  const draftRef = useRef<string | null>(null);
  // The description the draft started from, so a change made elsewhere meanwhile reseeds it.
  const baseRef = useRef<string | null>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const drafting = draft !== null;

  const start = () => {
    if (!editable || mutationLocked || drafting) return;
    draftRef.current = value ?? "";
    baseRef.current = value;
    setDraft(value ?? "");
  };
  const end = useCallback(() => {
    draftRef.current = null;
    setDraft(null);
  }, []);
  const commit = useCallback(() => {
    const next = draftRef.current?.trim() ?? null;
    end();
    if (next !== null && next !== (value ?? "").trim())
      onDescriptionChange(next || null);
  }, [end, onDescriptionChange, value]);

  // A save while the summary is being typed takes the typed text with it.
  useLayoutEffect(() => {
    if (!drafting) return;
    return registerBufferedEditorFlusher(commit);
  }, [drafting, commit]);
  // A proposal or a read-only switch ends the edit without writing.
  useLayoutEffect(() => {
    if (drafting && !editable) end();
  }, [drafting, editable, end]);
  // Ember or the YAML changed the description underneath the draft: start again from it.
  useLayoutEffect(() => {
    if (!drafting || value === baseRef.current) return;
    baseRef.current = value;
    draftRef.current = value ?? "";
    setDraft(value ?? "");
  }, [drafting, value]);
  useLayoutEffect(() => {
    const el = field.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [draft]);

  const empty = !value?.trim();
  if (empty && !editable) return null;
  const text = "text-[15.5px] leading-[1.6] text-foreground";
  return (
    <section
      aria-label="Summary"
      className={cn(
        "rounded-lg bg-slate-elevation4 px-5 py-4",
        empty &&
          !drafting &&
          !mutationLocked &&
          "cursor-text transition-colors hover:bg-slate-elevation5",
        className,
      )}
      onPointerDownCapture={onActivate}
      onFocusCapture={onActivate}
      onClick={start}
    >
      <p className="text-xs font-medium text-muted-foreground">Summary</p>
      {drafting ? (
        <textarea
          ref={field}
          autoFocus
          rows={1}
          aria-label="Summary"
          value={draft}
          readOnly={mutationLocked}
          placeholder={PROMPT}
          onChange={(event) => {
            draftRef.current = event.target.value;
            setDraft(event.target.value);
          }}
          onBlur={commit}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              event.stopPropagation();
              end();
            }
          }}
          className={cn(
            "mt-2 block w-full resize-none overflow-hidden bg-transparent caret-foreground outline-none placeholder:text-muted-foreground",
            text,
          )}
        />
      ) : !editable ? (
        <p className={cn("mt-2", text)}>
          <DocText value={value ?? ""} />
        </p>
      ) : (
        <button
          type="button"
          aria-disabled={mutationLocked || undefined}
          className={cn(
            "mt-2 flex w-full items-center gap-1.5 rounded text-left outline-none focus-visible:ring-2 focus-visible:ring-ring",
            mutationLocked && "cursor-default",
            empty
              ? cn(
                  "text-sm text-muted-foreground",
                  !mutationLocked && "cursor-text",
                )
              : text,
          )}
        >
          {empty && (
            <Pencil1Icon
              aria-hidden
              className={cn("size-3.5 shrink-0", mutationLocked && "invisible")}
            />
          )}
          {empty ? (
            PROMPT
          ) : (
            <span className="block">
              <DocText value={value ?? ""} />
            </span>
          )}
        </button>
      )}
    </section>
  );
}
