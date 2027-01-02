import { CrossCircledIcon } from "@radix-ui/react-icons";

import { CopyButton } from "@/components/CopyButton";
import { Status } from "@/api/types";
import { statusIsAFailureType } from "@/routes/tasks/types";
import { formatExecutionTime } from "@/util/timeFormat";
import { isRecord } from "@/util/utils";

import { keptFields } from "../../workflowRun/responseValueCaps";
import {
  agentStepCallActions,
  agentStepTrail,
  type AgentStepTrailEntry,
  calledBlock,
} from "../agentStepTrail";
import { isEmptyRunValue } from "../runProjections";
import { useSelectAgentStepCall } from "../useAgentStepTrail";
import { agentCallWords, fileName } from "./agentCallWords";
import type { BlockInPane } from "./BlockResultViews";
import { counted, NOTHING_TOLD, recordOf, textOf } from "./blockResult";
import { resolveBlockView } from "./blockViews";
import { LargeResult } from "./LargeResult";
import { CutNote } from "./resultRows";
import { handsOverAnswer } from "./stepAnswers";
import { StepFailure } from "./StepFailure";

const NO_WORDS: ReadonlySet<string> = new Set(Object.values(NOTHING_TOLD));

function longAnswer(value: unknown): value is string {
  return (
    typeof value === "string" && (value.length > 40 || value.includes("\n"))
  );
}

export function AnswerText({
  text,
  copy = true,
}: {
  text: string;
  copy?: boolean;
}) {
  return (
    <div className="flex shrink-0 items-start gap-1.5">
      <p className="min-w-0 max-w-prose whitespace-pre-wrap break-words text-xl leading-relaxed">
        {text}
      </p>
      {copy && (
        <CopyButton
          value={text}
          ariaLabel="Copy answer"
          className="size-7 shrink-0 text-muted-foreground hover:text-foreground max-md:-my-1.5 max-md:size-10"
        />
      )}
    </div>
  );
}

function AgentAnswer({ block, view }: Pick<BlockInPane, "block" | "view">) {
  if (view?.failed)
    return (
      <StepFailure
        status={block.status}
        reason={view.sentence}
        detail={view.detail}
      />
    );
  const value = view?.value;
  if (isEmptyRunValue(value)) {
    return (
      <h2 className="shrink-0 text-2xl font-semibold">
        {view && !("value" in view) ? view.sentence : "No answer"}
      </h2>
    );
  }
  if (longAnswer(value)) return <AnswerText text={value} />;
  if (isRecord(value)) {
    const { entries, total } = keptFields(value);
    const answer = entries.find(
      ([key, field]) =>
        (total === 1 ||
          /^(answer|result|summary|response|message)$/i.test(key)) &&
        longAnswer(field),
    );
    if (answer && typeof answer[1] === "string") {
      const rest = Object.fromEntries(
        entries.filter((entry) => entry !== answer),
      );
      return (
        <>
          <AnswerText text={answer[1]} />
          <LargeResult value={rest} />
          <CutNote shown={entries.length} total={total} />
        </>
      );
    }
  }
  return <LargeResult value={value} />;
}

function words(value: unknown) {
  const text = textOf(value)?.trim();
  if (!text || text.startsWith("{") || text.startsWith("[")) return null;
  const label = text.replace(/https?:\/\//gi, "");
  return /[.!?]["'”’)]*\s/.test(label) ? label : label.replace(/\.$/, "");
}

function CallRow({
  block,
  entry,
  number,
  select,
}: {
  block: BlockInPane["block"];
  entry: AgentStepTrailEntry;
  number: number;
  select: ReturnType<typeof useSelectAgentStepCall>;
}) {
  const { call, child, status } = entry;
  const actions = agentStepCallActions(block, call);
  const actionText = actions
    .map((action) => words(action.reasoning) ?? words(action.description))
    .filter(Boolean)
    .join(" · ");
  const definition = calledBlock(call);
  const address = textOf(recordOf(definition).file_url);
  const view =
    child &&
    resolveBlockView({
      block: child.block,
      children: child.children,
      definition,
      inputs: null,
      file: address ? { address, name: fileName(address) } : null,
      action: null,
      runFileUrls: [],
      parameters: [],
      mailboxNeedsReconnect: false,
      network: null,
      hidesValues: true,
    });
  const failed = statusIsAFailureType({ status }) || view?.failed;
  const told =
    view && !failed && !NO_WORDS.has(view.sentence)
      ? words(view.sentence)
      : null;
  const did = agentCallWords(call, failed ? Status.Failed : status);
  const description = actionText || told || words(did) || did;
  const reason = failed
    ? (words(child?.block.failure_reason) ??
      words(recordOf(call).failure_reason) ??
      words(actions.find((action) => statusIsAFailureType(action))?.response) ??
      words(view?.sentence))
    : null;
  const duration = formatExecutionTime(
    call.started_at,
    call.finished_at ?? null,
  );

  return (
    <li>
      <button
        type="button"
        onClick={() => select(block, entry)}
        className="flex w-full items-start gap-3 py-3 text-left text-sm hover:bg-slate-elevation3 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <span className="w-6 shrink-0 tabular-nums text-muted-foreground">
          {number}
        </span>
        <span className="min-w-0 flex-1">
          <span className="flex items-center gap-1.5">
            {failed ? (
              <CrossCircledIcon
                aria-label="Failed"
                className="size-4 shrink-0 text-destructive"
              />
            ) : null}
            <span
              className="line-clamp-1 min-w-0 break-words [@container_(max-width:640px)]:line-clamp-2"
              title={description}
            >
              {description}
            </span>
          </span>
          {reason ? (
            <span className="mt-1 block break-words text-muted-foreground">
              {reason}
            </span>
          ) : null}
        </span>
        {duration ? (
          <span
            className="max-w-[40%] truncate text-right tabular-nums text-muted-foreground"
            title={duration}
          >
            {duration}
          </span>
        ) : null}
      </button>
    </li>
  );
}

export function AgentResult({ result }: { result: BlockInPane }) {
  const { block, children, view } = result;
  const entries = agentStepTrail(block, children).filter(
    ({ call }) => !handsOverAnswer(call),
  );
  const select = useSelectAgentStepCall();
  return (
    <div className="flex size-full min-w-0 flex-col gap-7 overflow-auto p-6 text-foreground">
      <AgentAnswer block={block} view={view} />
      {entries.length ? (
        <section className="shrink-0 space-y-2">
          <div className="flex items-center gap-2">
            <h3 className="text-base font-medium">What it did</h3>
            <span className="text-sm tabular-nums text-muted-foreground">
              {counted(entries.length, "step")}
            </span>
          </div>
          <ol className="divide-y divide-border [container-type:inline-size]">
            {entries.map((entry, index) => (
              <CallRow
                key={entry.call.index}
                block={block}
                entry={entry}
                number={index + 1}
                select={select}
              />
            ))}
          </ol>
        </section>
      ) : null}
    </div>
  );
}
