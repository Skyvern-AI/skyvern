import { type KeyboardEvent, useLayoutEffect, useRef, useState } from "react";
import { cn } from "@/util/utils";
import { StatusDot } from "../../workflowRun/StatusDot";
import { ActionPicture } from "./ActionPicture";
import { actionShot, isLast } from "./pictureCrop";
import { actionGroups, groupPicture, type ActionEntry } from "./groupActions";
import type { BlockInPane } from "./BlockResultViews";
import { counted } from "./blockResult";
import { scrollToCenterInPane } from "./scrollToCenterInPane";
import { useSelectTimelineBlock } from "./useSelectTimelineBlock";

const FIRST_ROWS = 10;
const ROW =
  "w-full py-1.5 text-left text-sm max-md:py-2.5 hover:bg-slate-elevation3 focus:bg-slate-elevation3 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring";

function ActionGroup({
  group,
  block,
  running,
  open,
  returnId,
}: {
  group: ActionEntry[];
  block: BlockInPane["block"];
  running: boolean;
  open: (id: string) => void;
  returnId?: string;
}) {
  const [expanded, setExpanded] = useState(() =>
    group.some(
      ({ action }, i) => i >= FIRST_ROWS && action.action_id === returnId,
    ),
  );
  const returning = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const row = returning.current;
    if (!row) return;
    row.focus({ preventScroll: true });
    scrollToCenterInPane(row);
  }, [returnId]);
  const firstMore = useRef<HTMLButtonElement>(null);
  const showedMore = useRef(false);
  useLayoutEffect(() => {
    if (showedMore.current) firstMore.current?.focus({ preventScroll: true });
    showedMore.current = false;
  }, [expanded]);
  const [preload, setPreload] = useState(false);
  const [hovered, setHovered] = useState<string | null>(null);
  // Focus alone keeps the picture of the whole form: it also comes back from an action, or lands on the rows just shown.
  const [picked, setPicked] = useState<string | null>(null);
  const activeId = hovered ?? picked;
  const { selected, source } = groupPicture(group, activeId);
  const blockId = block.workflow_run_block_id;
  const last = isLast(source, block.actions ?? []);
  const rows = expanded ? group : group.slice(0, FIRST_ROWS);
  function pickNext(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const down = event.key === "ArrowDown";
    const next = rows[index + (down ? 1 : -1)];
    const { nextElementSibling, previousElementSibling } = event.currentTarget;
    const row = down ? nextElementSibling : previousElementSibling;
    if (!next || !(row instanceof HTMLElement)) return;
    event.preventDefault();
    row.focus();
    setHovered(null);
    setPicked(next.action.action_id);
  }
  const picture = {
    running,
    preload,
    ratio: group.some(({ action }) => action.target_box) ? 3 / 2 : 16 / 9,
    activeId,
    actions: group.map((row) => row.action),
    openAction: () => open(selected.action.action_id),
    label: ["Open action", selected.line.label, selected.line.detail]
      .filter(Boolean)
      .join(" "),
  };
  return (
    <li
      onMouseEnter={() => setPreload(true)}
      onFocus={() => setPreload(true)}
      className="grid grid-cols-[44%_minmax(0,1fr)] items-start gap-x-6 gap-y-3 py-5 first:pt-3 [@container_(max-width:640px)]:grid-cols-1"
    >
      <ActionPicture
        {...picture}
        selection={actionShot(source, blockId, true, last)}
        fallback={
          source.target_screenshot_artifact_id &&
          source.target_screenshot_artifact_id !==
            source.screenshot_artifact_id ? (
            <ActionPicture
              {...picture}
              selection={actionShot(source, blockId, false, last)}
            />
          ) : undefined
        }
      />
      <div className="grid min-w-0 grid-cols-[fit-content(40%)_minmax(0,1fr)] gap-x-4">
        {rows.map(({ action, words, line }, i) => (
          <button
            type="button"
            key={action.action_id}
            ref={
              action.action_id === returnId
                ? returning
                : i === FIRST_ROWS
                  ? firstMore
                  : undefined
            }
            className={cn(
              ROW,
              "col-span-full grid min-w-0 grid-cols-subgrid items-start",
            )}
            onClick={() => open(action.action_id)}
            onMouseEnter={() => setHovered(action.action_id)}
            onMouseLeave={() => setHovered(null)}
            onKeyDown={(event) => pickNext(event, i)}
            onBlur={() => setPicked(null)}
          >
            <span
              title={line.label}
              className={cn(
                "flex min-w-0 items-center gap-1.5",
                words.sentence && !words.value
                  ? "col-span-full"
                  : "text-muted-foreground",
              )}
            >
              {words.indicator && (
                <StatusDot status={words.indicator} isFinalized />
              )}
              <span className="truncate">{line.label}</span>
            </span>
            <span
              className={
                words.terminal ? "line-clamp-2 break-words" : "truncate"
              }
              title={line.detail ?? undefined}
            >
              {line.detail}
            </span>
            {line.note && (
              <span
                title={line.note}
                className="col-start-2 mt-1 line-clamp-2 break-words text-xs text-muted-foreground max-md:text-[13px]"
              >
                {line.note}
              </span>
            )}
          </button>
        ))}
        {!expanded && group.length > FIRST_ROWS && (
          <button
            className={cn(ROW, "col-span-full font-medium")}
            type="button"
            onClick={() => {
              showedMore.current = true;
              setExpanded(true);
            }}
          >
            Show {group.length - FIRST_ROWS} more
          </button>
        )}
      </div>
    </li>
  );
}

export function ActionGroups({
  block,
  runOver,
  returnId,
}: Pick<BlockInPane, "block" | "runOver"> & { returnId?: string }) {
  const select = useSelectTimelineBlock();
  if (!block.actions?.length) return null;
  return (
    <section className="shrink-0 space-y-2">
      <div className="flex items-center gap-2">
        <h3 className="text-base font-medium">What it did</h3>
        <span className="text-sm tabular-nums text-muted-foreground">
          {counted(block.actions.length, "action")}
        </span>
      </div>
      <ol className="divide-y divide-border [container-type:inline-size]">
        {actionGroups(block.actions, block.block_type).map((group) => (
          <ActionGroup
            key={group[0]!.action.action_id}
            group={group}
            returnId={returnId}
            running={!runOver}
            block={block}
            open={(id) => select(block, id)}
          />
        ))}
      </ol>
    </section>
  );
}
