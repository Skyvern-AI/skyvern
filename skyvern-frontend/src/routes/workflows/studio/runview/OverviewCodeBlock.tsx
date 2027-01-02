import { useMemo, useRef } from "react";
import { createPortal } from "react-dom";
import { MagnifyingGlassIcon } from "@radix-ui/react-icons";
import {
  EditorView,
  keymap,
  lineNumbers,
  type Extension,
} from "@uiw/react-codemirror";
import { openSearchPanel, search, searchKeymap } from "@codemirror/search";

import { CopyButton } from "@/components/CopyButton";
import { Button } from "@/components/ui/button";
import { CodeEditor } from "@/routes/workflows/components/CodeEditor";

const SCRIPT_SETUP = {
  foldGutter: false,
  highlightActiveLine: false,
  highlightActiveLineGutter: false,
};
const NO_EXTENSIONS: Extension[] = [];
const SEARCH_EXTENSIONS = [search(), keymap.of(searchKeymap)];

export function OverviewCodeBlock({
  value,
  maxHeight,
  fullHeight = false,
  extraExtensions = NO_EXTENSIONS,
  onEditorView,
  language = "json",
  firstLine = 1,
  errorLine,
  actionsContainer,
}: {
  value: string;
  maxHeight?: string;
  fullHeight?: boolean;
  extraExtensions?: Extension[];
  onEditorView?: (view: EditorView) => void;
  language?: "json" | "python";
  // The number of the first line, for a part of a longer code.
  firstLine?: number;
  errorLine?: number;
  actionsContainer?: HTMLElement | null;
}) {
  const viewRef = useRef<EditorView | null>(null);
  const extensions = useMemo(
    () => [
      ...SEARCH_EXTENSIONS,
      ...extraExtensions,
      lineNumbers({ formatNumber: (line) => String(line + firstLine - 1) }),
    ],
    [firstLine, extraExtensions],
  );

  const actions = (
    <div
      role="group"
      aria-label={language === "python" ? "Code actions" : "JSON actions"}
      className="flex items-center justify-end gap-1"
    >
      {errorLine ? (
        <span className="mr-auto text-xs tabular-nums text-muted-foreground">
          Line {errorLine}
        </span>
      ) : null}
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
    <div
      className={
        fullHeight
          ? "flex h-full min-h-0 flex-col gap-2"
          : "flex flex-col gap-1"
      }
    >
      {actionsContainer === undefined
        ? actions
        : actionsContainer
          ? createPortal(actions, actionsContainer)
          : null}
      <CodeEditor
        language={language}
        basicSetup={fullHeight ? SCRIPT_SETUP : undefined}
        value={value}
        readOnly
        maxHeight={fullHeight ? undefined : (maxHeight ?? "220px")}
        fullHeight={fullHeight}
        className={
          fullHeight ? "min-h-0 flex-1 overflow-hidden rounded-md" : undefined
        }
        ariaLabel={fullHeight ? "Python script" : undefined}
        fontSize={fullHeight ? 14 : undefined}
        extraExtensions={extensions}
        onEditorView={(view) => {
          viewRef.current = view;
          onEditorView?.(view);
        }}
      />
    </div>
  );
}
