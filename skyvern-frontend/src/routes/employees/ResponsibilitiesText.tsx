import { GrowingField } from "@/routes/employees/GrowingField";
import {
  type DraftLine,
  HEADINGS,
  joinLine,
  pastedText,
  splitLine,
  tidy,
} from "@/routes/employees/responsibilityLines";
import { cn } from "@/util/utils";
import { Fragment, type KeyboardEvent, useLayoutEffect, useRef } from "react";

type Props = {
  name: string;
  lines: DraftLine[];
  title?: string;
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

function placeCursor(field: HTMLTextAreaElement | undefined, offset: number) {
  field?.focus();
  field?.setSelectionRange(offset, offset);
}

export function ResponsibilitiesText({
  name,
  lines,
  title = "Responsibilities",
  readOnly,
  onChange,
}: Props) {
  const fields = useRef(new Map<string, HTMLTextAreaElement>());
  const cursor = useRef<{ key: string; offset: number }>();
  const labels = {
    does: `What ${name} does`,
    asks_first: "Asks you first",
    never: "Never",
  };

  useLayoutEffect(() => {
    if (!cursor.current) return;
    const { key, offset } = cursor.current;
    cursor.current = undefined;
    placeCursor(fields.current.get(key), offset);
  }, [lines]);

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
    // What stands below moves up. A click that has already begun would miss.
    if (document.querySelector(":active")) {
      window.setTimeout(dropEmptyLines, 50);
      return;
    }
    const field = document.activeElement;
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
      )}
    >
      {title && <h2 className="text-sm font-semibold leading-5">{title}</h2>}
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
            {group.map(({ key, text }) =>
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
                  {text}
                </p>
              ),
            )}
          </Fragment>
        );
      })}
    </div>
  );
}
