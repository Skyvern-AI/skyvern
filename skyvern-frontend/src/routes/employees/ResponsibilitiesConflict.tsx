import { Button } from "@/components/ui/button";
import { toast } from "@/components/ui/use-toast";
import { useConflictWords } from "@/routes/employees/conflictWords";
import {
  type DraftLine,
  hasLine,
  toDraftLines,
} from "@/routes/employees/responsibilityLines";
import { ResponsibilitiesText } from "@/routes/employees/ResponsibilitiesText";
import type { Employee, Responsibilities } from "@/routes/employees/types";
import { useEffect, useLayoutEffect, useRef } from "react";

type Props = {
  employee: Employee;
  theirs: Responsibilities;
  mine: DraftLine[];
  onKeepMine: () => Promise<boolean>;
  onTakeTheirs: () => void;
  onChosen?: (message: string) => void;
};

export function ResponsibilitiesConflict({
  employee,
  theirs,
  mine,
  onKeepMine,
  onTakeTheirs,
  onChosen = (title) => toast({ title, className: "[overflow-wrap:anywhere]" }),
}: Props) {
  const words = useConflictWords(employee)(theirs);
  const box = useRef<HTMLDivElement>(null);
  const text = useRef<HTMLDivElement>(null);
  const differ = theirs.lines.filter((line) => !hasLine(mine, line)).length;

  // Its lower edge cuts a row in half, so everybody sees that there's more.
  useLayoutEffect(() => {
    const area = text.current!;
    function fit() {
      const half = window.innerHeight / 2;
      const { scrollTop } = area;
      const middles = [...area.querySelectorAll("p")].flatMap((line) =>
        Array.from(
          { length: Math.floor(line.offsetHeight / 24) },
          (_, row) => line.offsetTop + 3 + 24 * row + 12 - scrollTop,
        ),
      );
      const goesOn = area.scrollHeight - scrollTop > half;
      const height = goesOn
        ? Math.max(...middles.filter((middle) => middle <= half))
        : half;
      area.style.maxHeight = `${height}px`;
    }
    // A text begins at its top or, if the first line that differs is further down, one
    // line before that one. Of a long line before it, only the end is in view.
    area.scrollTop = 0;
    fit();
    const first = area.querySelector("mark")?.parentElement;
    if (
      first &&
      first.offsetTop + first.offsetHeight > area.clientHeight - 30
    ) {
      const before = first.previousElementSibling as HTMLElement;
      area.scrollTop = Math.max(
        before.offsetTop - 10,
        first.offsetTop - area.clientHeight / 2,
      );
      fit();
    }
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, [theirs]);

  // Once, when the box comes. Nothing scrolls while somebody types.
  const appear = useRef(() => {
    if (!document.activeElement?.matches("input, textarea")) {
      box.current!.scrollIntoView({ block: "nearest" });
      return;
    }
    const { bottom } = box.current!.firstElementChild!.getBoundingClientRect();
    const view = window.visualViewport;
    if (bottom > (view ? view.offsetTop + view.height : window.innerHeight))
      toast({ ...words.below, className: "[overflow-wrap:anywhere]" });
  });

  // The second click of a double click on "Start" or "Save" lands here, and nobody
  // has read the box yet.
  const cameAt = useRef(Infinity);
  const isTooSoon = () => performance.now() - cameAt.current < 500;

  useEffect(() => {
    cameAt.current = performance.now();
    appear.current();
  }, []);

  async function keepMine() {
    if (isTooSoon()) return;
    if (await onKeepMine()) onChosen("Your text is saved");
  }

  function takeTheirs() {
    if (isTooSoon()) return;
    onTakeTheirs();
    onChosen(words.taken);
  }

  return (
    <div
      ref={box}
      role="group"
      aria-label={words.changed}
      className="scroll-mb-6 text-foreground [overflow-wrap:anywhere] max-md:scroll-mb-[calc(var(--phone-tab-bar-height,0px)+1.5rem)] max-md:scroll-mt-16"
    >
      <div
        role="alert"
        className="border-t border-border px-5 py-4 text-[15px] leading-[22px] max-md:px-4 max-md:py-3.5"
      >
        <p className="font-semibold">{words.changed}</p>
        <p>{words.unsaved}</p>
      </div>
      <div className="border-t border-border bg-slate-elevation1 pt-3.5 dark:bg-background">
        <div className="flex items-center gap-2 px-5 max-md:px-4">
          <h2 className="text-sm font-semibold leading-5">{words.theirs}</h2>
          {differ > 0 && (
            <span className="shrink-0 rounded-[4px] bg-indigo-600/[0.08] px-1.5 text-xs font-medium leading-5 text-indigo-600 dark:bg-indigo-300/[0.16] dark:text-indigo-300 max-md:text-[13px]">
              {differ === 1 ? "1 line differs" : `${differ} lines differ`}
            </span>
          )}
        </div>
        <div
          ref={text}
          onScroll={({ currentTarget }) =>
            currentTarget.toggleAttribute(
              "data-up",
              currentTarget.scrollTop > 1,
            )
          }
          className="relative overflow-y-auto [mask-image:linear-gradient(to_bottom,transparent_var(--gone,0px),#000_var(--up,0px),#000_calc(100%-14px),transparent)] data-[up]:[--gone:4px] data-[up]:[--up:22px]"
        >
          {theirs.lines.length > 0 ? (
            <ResponsibilitiesText
              name={employee.name}
              title=""
              lines={toDraftLines(theirs.lines)}
              other={mine}
            />
          ) : (
            <p className="px-5 pb-4 pt-2.5 text-[15px] leading-6 text-muted-foreground max-md:px-4 max-md:text-base">
              Empty
            </p>
          )}
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-end gap-x-4 gap-y-3 border-t border-border py-3 pl-5 pr-3 max-md:block max-md:px-4 max-md:pb-4">
        <p className="grow basis-72 text-sm leading-5 text-muted-foreground">
          {words.warning}
        </p>
        <div className="flex max-w-full gap-2 max-md:mt-3 max-md:flex-wrap">
          <Button
            type="button"
            variant="outline"
            onClick={takeTheirs}
            className="h-auto min-h-9 max-w-full whitespace-normal break-all py-0 leading-4 max-md:min-h-11 max-md:min-w-fit max-md:flex-1 max-md:px-3 md:min-w-0"
          >
            {words.take}
          </Button>
          <Button
            type="button"
            variant="outline"
            onClick={keepMine}
            className="max-md:h-11 max-md:flex-1 max-md:px-3"
          >
            {words.keep}
          </Button>
        </div>
      </div>
    </div>
  );
}
