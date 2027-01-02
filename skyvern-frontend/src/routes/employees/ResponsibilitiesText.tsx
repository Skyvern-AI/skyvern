import { GrowingField } from "@/routes/employees/GrowingField";
import {
  type DraftLine,
  HEADINGS,
  hasLine,
  joinLine,
  pastedText,
  splitLine,
  tidy,
} from "@/routes/employees/responsibilityLines";
import { diffWords } from "@/routes/workflows/editor/panels/workflowReviewDiff";
import { cn } from "@/util/utils";
import { ChevronRightIcon } from "@radix-ui/react-icons";
import { Fragment, type KeyboardEvent, useLayoutEffect, useRef } from "react";
import { Link } from "react-router-dom";

type Props = {
  name: string;
  lines: DraftLine[];
  title?: string;
  saved?: DraftLine[];
  // Somebody else's text, to compare this one with.
  other?: Pick<DraftLine, "heading" | "text">[];
  to?: string;
  readOnly?: boolean;
  onChange?: (
    update: (lines: DraftLine[]) => DraftLine[],
    lineDone?: boolean,
  ) => void;
};

const examples = {
  does: "For example: answer the emails in our support inbox",
  asks_first: "For example: before an answer goes out",
  never: "For example: promise a refund",
};

function markedCopy(before: string, after: string) {
  const words =
    /[\p{L}\p{N}_]+(?:['’@.,:/&+-]+[\p{L}\p{N}_]+)*|[^\s\p{L}\p{N}_]/gu;
  let rest = after;
  const parts = diffWords(before, after, words).after.map(
    ({ changed, text }, index) => {
      let end = 0;
      for (const sign of text) end = rest.indexOf(sign, end) + sign.length;
      const part = rest.slice(0, end);
      rest = rest.slice(end);
      if (!changed) return part;
      const start = Math.max(part.search(/\S/), part.search(/[^\s,.;:!?]/));
      return (
        <Fragment key={index}>
          {part.slice(0, start)}
          <mark className="rounded-[2px] bg-indigo-600/[0.08] text-transparent shadow-[0_0_0_2px_rgba(79,70,229,0.08)] [box-decoration-break:clone] dark:bg-indigo-300/[0.16] dark:shadow-[0_0_0_2px_rgba(165,180,252,0.16)]">
            {part.slice(start)}
          </mark>
        </Fragment>
      );
    },
  );
  return [...parts, rest];
}

function placeCursor(field: HTMLTextAreaElement | undefined, offset: number) {
  field?.focus();
  field?.setSelectionRange(offset, offset);
}

export function ResponsibilitiesText({
  name,
  lines,
  title = "Responsibilities",
  saved,
  other,
  to,
  readOnly,
  onChange,
}: Props) {
  const fields = useRef(new Map<string, HTMLTextAreaElement>());
  const cursor = useRef<{ key: string; offset: number }>();
  const labels = {
    does: `What ${name} does`,
    asks_first: onChange || other ? "Asks you first" : "Asks first",
    never: "Never",
  };

  useLayoutEffect(() => {
    if (!cursor.current) return;
    const { key, offset } = cursor.current;
    cursor.current = undefined;
    placeCursor(fields.current.get(key), offset);
  }, [lines]);

  // New words, or beside somebody else's text the lines that it doesn't have.
  function marked(line: DraftLine) {
    const { key, id, text } = line;
    if (other)
      return text.trim() && !hasLine(other, line) ? (
        <mark className="-mx-1.5 -my-0.5 block w-fit max-w-[calc(100%+0.75rem)] rounded-md bg-indigo-600/[0.08] px-1.5 py-0.5 text-inherit dark:bg-indigo-300/[0.16]">
          {text}
        </mark>
      ) : undefined;
    if (!saved || !text) return;
    const old =
      saved.find((item) => item.id === id) ??
      saved.find((item) => item.key === key);
    return markedCopy(old?.text ?? "", text);
  }

  function edit(key: string, value: string, offset?: number) {
    onChange?.((current) => {
      if (offset === undefined) {
        return current.map((line) =>
          line.key === key ? { ...line, text: value } : line,
        );
      }
      const split = splitLine(current, key, value, offset);
      cursor.current = split.cursor;
      return split.lines;
    }, value.includes("\n"));
  }

  function followArrow(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.shiftKey || event.altKey || event.ctrlKey || event.metaKey)
      return;
    const field = event.currentTarget;
    const { selectionStart, selectionEnd, value } = field;
    const down = event.key === "ArrowDown";
    const index = lines.findIndex((line) => line.key === field.dataset.line);
    const next = lines[down ? index + 1 : index - 1];
    if (!next) return;
    const leave = () =>
      placeCursor(fields.current.get(next.key), down ? 0 : next.text.length);
    if (down ? selectionStart === value.length : !selectionEnd) {
      event.preventDefault();
      leave();
      return;
    }
    // In the first and the last row, some browsers don't move the cursor at all.
    window.requestAnimationFrame(() => {
      if (
        document.activeElement === field &&
        field.selectionStart === selectionStart &&
        field.selectionEnd === selectionEnd
      )
        leave();
    });
  }

  function dropEmptyLines() {
    const field = document.activeElement;
    // What stands below moves up. A click that has already begun would miss.
    if (document.querySelector(":active")) {
      window.setTimeout(dropEmptyLines, 50);
      return;
    }
    onChange?.((current) =>
      tidy(
        current,
        field instanceof HTMLElement ? field.dataset.line : undefined,
      ),
    );
  }

  return (
    <div
      className={cn(
        "px-5 pb-[17px] text-[15px] leading-6 text-foreground [overflow-wrap:anywhere] max-md:px-4 max-md:pb-[13px] max-md:text-base max-md:leading-6",
        title && "pt-[18px] max-md:pt-4",
        to && "relative",
      )}
    >
      {title && (
        <h2 className="text-sm font-semibold leading-5">
          {to ? (
            <Link
              to={to}
              className="flex items-center justify-between after:absolute after:inset-0 after:rounded-2xl after:transition-shadow hover:after:shadow-[0_12px_32px_rgba(0,0,0,0.08)] focus-visible:outline-none focus-visible:after:ring-2 focus-visible:after:ring-ring/40 motion-reduce:after:transition-none dark:hover:after:shadow-[0_12px_32px_rgba(0,0,0,0.35)]"
            >
              {title}
              <ChevronRightIcon
                aria-hidden
                className="size-4 text-muted-foreground"
              />
            </Link>
          ) : (
            title
          )}
        </h2>
      )}
      {HEADINGS.map((heading) => {
        const group = lines.filter(
          (line) => line.heading === heading && (onChange || line.text.trim()),
        );
        if (!group.length) return null;
        return (
          <Fragment key={heading}>
            <h3 className="mb-px mt-[13px] text-[13px] font-medium leading-5 text-muted-foreground first-of-type:mt-3">
              {labels[heading]}
            </h3>
            {group.map(({ key, id, text }) =>
              onChange ? (
                <GrowingField
                  key={key}
                  ref={(field) => {
                    if (field) fields.current.set(key, field);
                    else fields.current.delete(key);
                  }}
                  data-line={key}
                  aria-label={labels[heading]}
                  className="py-[3px]"
                  readOnly={readOnly}
                  value={text}
                  copy={marked({ key, id, heading, text })}
                  placeholder={
                    group.length === 1 && !text ? examples[heading] : undefined
                  }
                  onChange={({ currentTarget, nativeEvent }) => {
                    const { value, selectionStart } = currentTarget;
                    if (value.includes("\n")) {
                      if (
                        (nativeEvent as InputEvent).isComposing ||
                        (!text && value === "\n")
                      )
                        return;
                      edit(key, value, selectionStart);
                    } else {
                      edit(key, value);
                    }
                  }}
                  onPaste={(event) => {
                    const pasted = event.clipboardData.getData("text/plain");
                    if (readOnly || !/[\r\n]/.test(pasted)) return;
                    event.preventDefault();
                    const { selectionStart, selectionEnd, value } =
                      event.currentTarget;
                    const prefix =
                      value.slice(0, selectionStart) + pastedText(pasted);
                    edit(
                      key,
                      prefix + value.slice(selectionEnd),
                      prefix.length,
                    );
                  }}
                  onKeyDown={(event) => {
                    if (event.nativeEvent.isComposing) return;
                    if (event.key === "ArrowUp" || event.key === "ArrowDown")
                      followArrow(event);
                    if (
                      readOnly ||
                      event.key !== "Backspace" ||
                      event.currentTarget.selectionEnd
                    )
                      return;
                    onChange((current) => {
                      const joined = joinLine(current, key);
                      if (!joined) return current;
                      event.preventDefault();
                      cursor.current = joined.cursor;
                      return joined.lines;
                    });
                  }}
                  onBlur={() => window.setTimeout(dropEmptyLines)}
                />
              ) : (
                <p key={key} className="whitespace-pre-wrap py-[3px]">
                  {marked({ key, id, heading, text }) ?? text}
                </p>
              ),
            )}
          </Fragment>
        );
      })}
    </div>
  );
}
