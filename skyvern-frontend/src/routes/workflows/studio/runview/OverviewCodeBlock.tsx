import { useMemo, useRef } from "react";
import { createPortal } from "react-dom";
import { MagnifyingGlassIcon } from "@radix-ui/react-icons";
import { EditorView, keymap, lineNumbers } from "@uiw/react-codemirror";
import { openSearchPanel, search, searchKeymap } from "@codemirror/search";

import { CopyButton } from "@/components/CopyButton";
import { Button } from "@/components/ui/button";
import { CodeEditor } from "@/routes/workflows/components/CodeEditor";

const SEARCH_EXTENSIONS = [search(), keymap.of(searchKeymap)];

export function OverviewCodeBlock({
  value,
  maxHeight = "220px",
  language = "json",
  firstLine = 1,
  actionsContainer,
}: {
  value: string;
  maxHeight?: string;
  language?: "json" | "python";
  // The number of the first line, for a part of a longer code.
  firstLine?: number;
  actionsContainer?: HTMLElement | null;
}) {
  const viewRef = useRef<EditorView | null>(null);
  const extensions = useMemo(
    () => [
      ...SEARCH_EXTENSIONS,
      lineNumbers({ formatNumber: (line) => String(line + firstLine - 1) }),
    ],
    [firstLine],
  );

  const actions = (
    <div
      role="group"
      aria-label={language === "python" ? "Code actions" : "JSON actions"}
      className="flex items-center justify-end gap-1"
    >
      <Button
        size="icon"
        variant="ghost"
        aria-label="Search"
        className="h-7 w-7 bg-slate-elevation3/80 text-muted-foreground backdrop-blur hover:bg-slate-elevation4 hover:text-foreground"
        onClick={() => {
          const view = viewRef.current;
          if (view) {
            openSearchPanel(view);
          }
        }}
      >
        <MagnifyingGlassIcon />
      </Button>
      <CopyButton
        value={value}
        className="h-7 w-7 bg-slate-elevation3/80 text-muted-foreground backdrop-blur hover:bg-slate-elevation4 hover:text-foreground"
      />
    </div>
  );

  return (
    <div className="flex flex-col gap-1">
      {actionsContainer === undefined
        ? actions
        : actionsContainer
          ? createPortal(actions, actionsContainer)
          : null}
      <CodeEditor
        language={language}
        value={value}
        readOnly
        maxHeight={maxHeight}
        extraExtensions={extensions}
        onEditorView={(view) => {
          viewRef.current = view;
        }}
      />
    </div>
  );
}
