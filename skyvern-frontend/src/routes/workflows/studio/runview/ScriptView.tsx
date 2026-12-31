import { useMemo } from "react";
import { countColumn, type Range, RangeSet } from "@codemirror/state";
import {
  Decoration,
  EditorView,
  GutterMarker,
  gutterLineClass,
  scrollPastEnd,
  WidgetType,
} from "@codemirror/view";
import type { WorkflowRunBlock } from "../../types/workflowRunTypes";
import { describeCodeBlockFailure } from "../../workflowRun/codeBlockFailure";
import { failedLineOf } from "./blockFailure";
import { recordOf, textOf } from "./blockResult";
import { TUNNEL_ADVICE } from "./failureTips";
import { OverviewCodeBlock } from "./OverviewCodeBlock";
import { StepFailure } from "./StepFailure";

class ErrorNumber extends GutterMarker {
  elementClass = "!text-destructive-text font-semibold";
}

class ErrorMessage extends WidgetType {
  constructor(
    readonly message: string | null,
    readonly advice: string | null,
    readonly indent: number,
  ) {
    super();
  }
  toDOM() {
    const el = document.createElement("div");
    el.className =
      "whitespace-pre-wrap break-words px-1 py-1 text-destructive-text";
    el.style.paddingLeft = `calc(4px + ${this.indent}ch)`;
    el.textContent = this.message;
    if (this.advice) {
      const advice = document.createElement("div");
      advice.className = "max-w-3xl pt-1 font-sans text-muted-foreground";
      advice.textContent = this.advice;
      el.append(advice);
    }
    return el;
  }
}

function centerFailure(view: EditorView, line: number) {
  const from = view.state.doc.line(line).from;
  view.dispatch({ effects: EditorView.scrollIntoView(from, { y: "center" }) });

  // Once the wrapped lines are laid out, snap the top edge to a source line.
  requestAnimationFrame(() => {
    if (!view.dom.isConnected) return;
    view.requestMeasure({
      read(editor) {
        const scroller = editor.scrollDOM;
        const padding = editor.documentPadding.top;
        const center =
          editor.lineBlockAt(from).top + editor.defaultLineHeight / 2;
        const target = center - scroller.clientHeight / 2;
        if (target <= 0) return 0;
        const first = editor.lineBlockAtHeight(target);
        const top =
          first.bottom - target < target - first.top ? first.bottom : first.top;
        return Math.floor(top + padding);
      },
      write(top, editor) {
        editor.scrollDOM.scrollTop = top;
      },
    });
  });
}

export function ScriptView({
  script,
  line,
  message = null,
  advice = null,
}: {
  script: string;
  line?: number;
  message?: string | null;
  advice?: string | null;
}) {
  const extensions = useMemo(() => {
    const lines = EditorView.decorations.compute(["doc"], (state) => {
      const marks: Range<Decoration>[] = [];
      for (let i = 1; i <= state.doc.lines; i++) {
        const { from, to, text } = state.doc.line(i);
        const indent = countColumn(
          text.match(/^[ \t]*/)?.[0] ?? "",
          state.tabSize,
        );
        const hanging = indent + 2;
        marks.push(
          Decoration.line({
            class:
              i === line
                ? "!bg-destructive/10 border-l-2 border-destructive"
                : undefined,
            attributes: {
              style: `padding-left: calc(${i === line ? 2 : 4}px + ${hanging}ch); text-indent: -${hanging}ch`,
            },
          }).range(from),
        );
        if (i === line && (message || advice)) {
          marks.push(
            Decoration.widget({
              widget: new ErrorMessage(message, advice, indent),
              block: true,
              side: 1,
            }).range(to),
          );
        }
      }
      return Decoration.set(marks);
    });
    if (!line) return [lines];
    return [
      lines,
      scrollPastEnd(),
      gutterLineClass.compute(["doc"], ({ doc }) =>
        RangeSet.of(new ErrorNumber().range(doc.line(line).from)),
      ),
    ];
  }, [line, message, advice]);
  return (
    <OverviewCodeBlock
      value={script}
      language="python"
      fullHeight
      errorLine={line}
      extraExtensions={extensions}
      onEditorView={(view) => {
        if (line) centerFailure(view, line);
      }}
    />
  );
}

export function FailedScript({
  block,
  sentence,
  detail,
  script,
}: {
  block: WorkflowRunBlock;
  sentence: string;
  detail: string | null;
  script?: string;
}) {
  const failure = describeCodeBlockFailure(block);
  // In a run that lost its inbox the detail is the reason, and no advice on the code can help.
  const advice =
    detail === failure?.guidance || detail === TUNNEL_ADVICE ? detail : null;
  const facts = recordOf(recordOf(block.output).code_failure);
  const line =
    failure?.line ?? (typeof facts.line === "number" ? facts.line : null);
  const message =
    failure?.message ?? textOf(facts.message) ?? textOf(block.failure_reason);
  const sourceLine = failure?.sourceLine ?? textOf(facts.source_line);
  const mark =
    line && failedLineOf(script, line, sourceLine) ? line : undefined;
  return (
    <>
      <StepFailure status={block.status} reason={sentence} />
      {!mark && (line || message || advice) ? (
        <div className="shrink-0 space-y-1 whitespace-pre-wrap break-words font-mono text-sm text-muted-foreground">
          {line ? <div>Line {line}</div> : null}
          {sourceLine ? <div>{sourceLine}</div> : null}
          {message ? <div>{message}</div> : null}
          {advice ? <div className="max-w-3xl font-sans">{advice}</div> : null}
        </div>
      ) : null}
      {script ? (
        <div className="min-h-48 flex-1">
          <ScriptView
            script={script}
            line={mark}
            message={message}
            advice={advice}
          />
        </div>
      ) : null}
    </>
  );
}
