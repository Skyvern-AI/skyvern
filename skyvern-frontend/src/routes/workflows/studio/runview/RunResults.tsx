import { useQueries, useQueryClient } from "@tanstack/react-query";
import { ReloadIcon } from "@radix-ui/react-icons";
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { isForbiddenError } from "@/api/forbidden";
import {
  Status,
  type DownloadedFileInfo,
  type WorkflowRunApiResponse,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import {
  getActiveOrgQueryKeyScope,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";
import { useRunPaneViewStore } from "@/store/useRunPaneViewStore";
import { compactLocalDateTime, parseServerDate } from "@/util/timeFormat";
import { cn, isRecord } from "@/util/utils";

import { useGlobalWorkflowsQuery } from "../../hooks/useGlobalWorkflowsQuery";
import { workflowRunByIdQueryOptions } from "../../hooks/useWorkflowRunQuery";
import { useWorkflowRunsQuery } from "../../hooks/useWorkflowRunsQuery";
import {
  filenameForDownloadedFileUrl,
  runDownloadRefresh,
} from "../../workflowRun/blockDownloadedFiles";
import { runIsLogicallyActive } from "../../workflowRun/runRetryState";
import { runHasOutputs } from "../runProjections";
import { useStudioPanes } from "../useStudioPanes";
import { RunDataHeading } from "./RunDataTable";
import { RunOutputsSection, type RunOutputFile } from "./RunOutputsSection";
import {
  numericResultFields,
  readResultField,
  type ResultFieldPath,
  type ResultGapReason,
  resultFieldKey,
  resultFieldLabel,
  runBlockTypes,
} from "./runResultFields";

type RunDetail = WorkflowRunStatusApiResponseWithWorkflow;

type RunReading =
  | { kind: "loading" }
  | { kind: "unreadable" }
  | { kind: "ready"; run: RunDetail };

type ChartEntry = {
  runId: string;
  finishedAt: Date | null;
} & (
  | { kind: "point"; value: number }
  | { kind: "loading" }
  | { kind: "gap"; reason: string; unreadable?: boolean }
);

const RUN_LIMIT = 20;
const MAX_CONCURRENT_READS = 2;
const COMPLETED_ONLY = [Status.Completed];
const MENU_CLASS =
  "max-w-[min(var(--radix-select-content-available-width),40rem)] [overflow-wrap:anywhere]";

const GAP_TEXT: Record<ResultGapReason, string> = {
  missing: "Not in this run's output",
  "not-a-number": "Not a number",
  redacted: "Redacted",
  "too-large": "Too large to show",
};

/**
 * Results across the workflow's completed runs: one run's output table, and one
 * numeric field charted over the listed runs. `runInView` only says when to read the list again.
 */
export function RunResults({ runInView }: { runInView?: RunDetail }) {
  const organizationId = useActiveOrgId();
  const workflowPermanentId = useWorkflowPermanentId();
  const scope = `${organizationId}:${workflowPermanentId}`;
  return (
    <RunResultsBody
      key={scope}
      scope={scope}
      runInView={runInView}
      workflowPermanentId={workflowPermanentId}
    />
  );
}

function RunResultsBody({
  scope,
  runInView,
  workflowPermanentId,
}: {
  scope: string;
  runInView: RunDetail | undefined;
  workflowPermanentId: string | undefined;
}) {
  const savedPick = useRunPaneViewStore((s) => s.resultsPick);
  const setResultsPick = useRunPaneViewStore((s) => s.setResultsPick);
  const pick = savedPick?.scope === scope ? savedPick : null;
  const field = pick?.field ?? null;
  const paneOpen = useStudioPanes().panes.includes("overview");
  const globalWorkflows = useGlobalWorkflowsQuery();
  // Do not poll this list: no index covers the status filter, so one read can walk the workflow's whole run history.
  const list = useWorkflowRunsQuery({
    workflowPermanentId,
    page: 1,
    pageSize: RUN_LIMIT,
    statusFilters: COMPLETED_ONLY,
    staleTime: 0,
    enabled: paneOpen,
  });
  const { refetch: refetchList } = list;
  const activeRunId = useRef<string>();
  const runInViewId = runInView?.workflow_run_id;
  const runInViewActive = !!runInView && runIsLogicallyActive(runInView);
  const runInViewCompleted =
    !runInViewActive && runInView?.status === Status.Completed;
  useEffect(() => {
    if (runInViewActive) {
      activeRunId.current = runInViewId;
    } else if (
      paneOpen &&
      runInViewCompleted &&
      activeRunId.current === runInViewId
    ) {
      activeRunId.current = undefined;
      void refetchList({ cancelRefetch: false });
    }
  }, [paneOpen, refetchList, runInViewActive, runInViewCompleted, runInViewId]);
  const rows = list.data ?? [];
  const picked = rows.find((row) => row.workflow_run_id === pick?.runId);
  const selected = picked ?? rows[0];
  const { readings, retry, retryBlocked } = useRunDetails({
    rows,
    selectedRunId: selected?.workflow_run_id,
    readAll: field !== null,
    listReadAt: list.dataUpdatedAt,
    workflowPermanentId,
  });

  // The list waits for the global workflows, so their failure would otherwise load forever.
  if (
    list.isLoadingError ||
    isForbiddenError(list.error) ||
    globalWorkflows.isLoadingError
  ) {
    return (
      <ResultsMessage tone="error">
        Couldn&apos;t load this workflow&apos;s runs
        <Button
          size="sm"
          variant="secondary"
          className="max-md:h-11"
          disabled={list.isFetching || globalWorkflows.isFetching}
          onClick={() => {
            if (globalWorkflows.isLoadingError) void globalWorkflows.refetch();
            else void list.refetch();
          }}
        >
          Try again
        </Button>
      </ResultsMessage>
    );
  }
  if (list.data === undefined) {
    return <ResultsLoading>Loading completed runs…</ResultsLoading>;
  }
  if (!selected) {
    return <ResultsMessage>No completed runs yet</ResultsMessage>;
  }

  const selectedId = selected.workflow_run_id;
  const reading: RunReading = readings.get(selectedId) ?? { kind: "loading" };
  return (
    <div className="flex h-full min-h-0 flex-col gap-6 overflow-y-auto p-2">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <Select
          value={selectedId}
          onValueChange={(runId) => setResultsPick({ scope, runId, field })}
        >
          <SelectTrigger
            aria-label="Completed run"
            className="w-80 max-w-full max-md:h-11"
          >
            <SelectValue>{runTimeLabel(selected)}</SelectValue>
          </SelectTrigger>
          <SelectContent className={MENU_CLASS}>
            {rows.map((row) => (
              <SelectItem key={row.workflow_run_id} value={row.workflow_run_id}>
                <span className="mr-2 whitespace-nowrap">
                  {runTimeLabel(row)}
                </span>
                <span className="inline-block font-mono text-xs text-muted-foreground">
                  {row.workflow_run_id}
                </span>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <RunLink runId={selectedId} />
        {rows.length === RUN_LIMIT ? (
          <span className="text-xs text-muted-foreground">
            Covers the latest {RUN_LIMIT} completed runs
          </span>
        ) : null}
        {pick && !picked ? (
          <span role="status" className="text-xs text-muted-foreground">
            The run you had open is no longer in this list. Showing the newest.
          </span>
        ) : null}
      </div>
      {reading.kind === "loading" ? (
        <ResultsLoading>Loading this run&apos;s output…</ResultsLoading>
      ) : reading.kind === "unreadable" ? (
        <ResultsMessage tone="error">
          Couldn&apos;t read this run
          <Button
            size="sm"
            variant="secondary"
            className="max-md:h-11"
            disabled={retryBlocked}
            onClick={() => retry(selectedId)}
          >
            Try again
          </Button>
        </ResultsMessage>
      ) : (
        <SelectedRunTable
          key={selectedId}
          run={reading.run}
          refetch={() => retry(selectedId, { force: true })}
        />
      )}
      <section
        aria-label="Chart"
        className="flex flex-col gap-3 border-t border-border pt-4"
      >
        <RunDataHeading title="Chart a number across runs" />
        <FieldPicker
          run={reading.kind === "ready" ? reading.run : null}
          field={field}
          onSelect={(next) =>
            setResultsPick({ scope, runId: selectedId, field: next })
          }
        />
        {field ? (
          <ResultsChart
            label={resultFieldLabel(field)}
            entries={chartEntries(rows, readings, field)}
            retryBlocked={retryBlocked}
            onRetry={(runId) => void retry(runId)}
          />
        ) : null}
      </section>
    </div>
  );
}

function useRunDetails({
  rows,
  selectedRunId,
  readAll,
  listReadAt,
  workflowPermanentId,
}: {
  rows: ReadonlyArray<WorkflowRunApiResponse>;
  selectedRunId: string | undefined;
  readAll: boolean;
  listReadAt: number;
  workflowPermanentId: string | undefined;
}) {
  const queryClient = useQueryClient();
  const credentialGetter = useCredentialGetter();
  const orgScope = getActiveOrgQueryKeyScope(useActiveOrgId());
  const options = rows.map((row) =>
    workflowRunByIdQueryOptions(
      credentialGetter,
      row.workflow_run_id,
      orgScope,
    ),
  );
  const states = options.map(({ queryKey }) =>
    queryClient.getQueryState<RunDetail>(queryKey),
  );
  // Counts reads that other panes started too, since they share these cache entries.
  const readsInFlight = () =>
    options.filter(({ queryKey }) => {
      const state = queryClient.getQueryState(queryKey);
      return state !== undefined && state.fetchStatus !== "idle";
    }).length;

  const enabled = new Set<string>();
  let freeSlots = MAX_CONCURRENT_READS - readsInFlight();
  const byPriority = rows
    .map((row, index) => ({ runId: row.workflow_run_id, state: states[index] }))
    .filter(({ runId }) => readAll || runId === selectedRunId)
    .sort(
      (a, b) =>
        Number(b.runId === selectedRunId) - Number(a.runId === selectedRunId),
    );
  for (const { runId, state } of byPriority) {
    if (state && state.fetchStatus !== "idle") {
      enabled.add(runId);
    } else if (!isSettled(state, listReadAt) && freeSlots > 0) {
      enabled.add(runId);
      freeSlots -= 1;
    }
  }

  const results = useQueries({
    queries: options.map((option, index) => ({
      ...option,
      staleTime: 0,
      refetchOnMount: true,
      refetchInterval: false as const,
      enabled: enabled.has(rows[index]?.workflow_run_id ?? ""),
    })),
  });

  const readings = new Map<string, RunReading>();
  results.forEach((result, index) => {
    const runId = rows[index]?.workflow_run_id;
    if (!runId) return;
    const { data, status, fetchStatus, dataUpdatedAt } = result;
    if (
      status !== "error" &&
      data?.status === Status.Completed &&
      data.workflow_run_id === runId &&
      data.workflow?.workflow_permanent_id === workflowPermanentId
    ) {
      readings.set(runId, { kind: "ready", run: data });
    } else {
      const waiting =
        fetchStatus !== "idle" ||
        !isSettled({ status, data, dataUpdatedAt }, listReadAt);
      readings.set(runId, { kind: waiting ? "loading" : "unreadable" });
    }
  });

  return {
    readings,
    retryBlocked: readsInFlight() >= MAX_CONCURRENT_READS,
    // `force` is for a user's file download, which must renew an expired link even while reads run.
    retry: async (runId: string, { force = false } = {}) => {
      if (!force && readsInFlight() >= MAX_CONCURRENT_READS) return undefined;
      const index = rows.findIndex((row) => row.workflow_run_id === runId);
      return results[index]?.refetch({ cancelRefetch: false });
    },
  };
}

function isSettled(
  state:
    | {
        status: "pending" | "error" | "success";
        data: RunDetail | undefined;
        dataUpdatedAt: number;
      }
    | undefined,
  listReadAt: number,
): boolean {
  if (!state) return false;
  return (
    state.status === "error" ||
    state.data?.status === Status.Completed ||
    // The list already called this run completed, so a newer answer that disagrees is final.
    (state.data !== undefined && state.dataUpdatedAt >= listReadAt)
  );
}

function chartEntries(
  rows: ReadonlyArray<WorkflowRunApiResponse>,
  readings: ReadonlyMap<string, RunReading>,
  field: ResultFieldPath,
): Array<ChartEntry> {
  return rows
    .map((row): ChartEntry => {
      const base = {
        runId: row.workflow_run_id,
        finishedAt: parseServerDate(row.finished_at),
      };
      if (!base.finishedAt) {
        return { ...base, kind: "gap", reason: "No completion time" };
      }
      const reading = readings.get(row.workflow_run_id);
      if (!reading || reading.kind === "loading") {
        return { ...base, kind: "loading" };
      }
      if (reading.kind === "unreadable") {
        return {
          ...base,
          kind: "gap",
          reason: "Could not be read",
          unreadable: true,
        };
      }
      const value = readResultField(reading.run, field);
      return value.kind === "point"
        ? { ...base, ...value }
        : { ...base, kind: "gap", reason: GAP_TEXT[value.reason] };
    })
    .sort(
      (a, b) =>
        (a.finishedAt?.getTime() ?? Infinity) -
          (b.finishedAt?.getTime() ?? Infinity) || 0,
    );
}

function SelectedRunTable({
  run,
  refetch,
}: {
  run: RunDetail;
  refetch: () => Promise<
    { data?: RunDetail | undefined; isError: boolean } | undefined
  >;
}) {
  const blockTypes = useMemo(() => runBlockTypes(run), [run]);
  if (!runHasOutputs(run)) {
    return <ResultsMessage>No output captured for this run</ResultsMessage>;
  }
  return (
    <RunOutputsSection
      outputs={run.outputs}
      extractedInformation={
        (run.outputs?.extracted_information ?? null) as Record<
          string,
          unknown
        > | null
      }
      files={outputFiles(
        run,
        async () => (await refetch()) ?? { isError: true },
      )}
      errors={(run.errors ?? []).filter(isRecord)}
      observerOutput={run.task_v2?.output ?? null}
      webhookFailureReason={
        run.task_v2?.webhook_failure_reason ?? run.webhook_failure_reason
      }
      blockTypes={blockTypes}
    />
  );
}

function outputFiles(
  run: RunDetail,
  refetch: () => Promise<{ data?: RunDetail; isError: boolean }>,
): Array<RunOutputFile> {
  const byUrl = new Map<string, DownloadedFileInfo | undefined>(
    (run.downloaded_files ?? []).map((file) => [file.url, file]),
  );
  for (const url of run.downloaded_file_urls ?? []) {
    if (!byUrl.has(url)) byUrl.set(url, undefined);
  }
  return Array.from(byUrl, ([url, file]) => ({
    url,
    filename: file?.filename || filenameForDownloadedFileUrl(url),
    size: file?.file_size ?? null,
    refreshHref: runDownloadRefresh(url, file, refetch),
  }));
}

function FieldPicker({
  run,
  field,
  onSelect,
}: {
  run: RunDetail | null;
  field: ResultFieldPath | null;
  onSelect: (field: ResultFieldPath) => void;
}) {
  const [open, setOpen] = useState(false);
  const runFields = useMemo(() => (run ? numericResultFields(run) : []), [run]);
  const selectedKey = field ? resultFieldKey(field) : "";
  const fields =
    field && !runFields.some((path) => resultFieldKey(path) === selectedKey)
      ? [field, ...runFields]
      : runFields;
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm text-muted-foreground">
      {fields.length > 0 || !run ? (
        <Select
          open={open}
          onOpenChange={setOpen}
          value={selectedKey}
          disabled={fields.length === 0}
          onValueChange={(key) => {
            const next = fields.find((path) => resultFieldKey(path) === key);
            if (next) onSelect(next);
          }}
        >
          <SelectTrigger
            aria-label="Number to chart"
            className="w-72 max-w-full text-foreground max-md:h-11 [&>svg]:shrink-0"
          >
            <SelectValue placeholder="Choose a number">
              {field ? resultFieldLabel(field) : null}
            </SelectValue>
          </SelectTrigger>
          {/* Radix renders a closed select's items too, and a large output can hold thousands of numbers. */}
          <SelectContent className={MENU_CLASS}>
            {open
              ? fields.map((path) => (
                  <SelectItem
                    key={resultFieldKey(path)}
                    value={resultFieldKey(path)}
                  >
                    {resultFieldLabel(path)}
                  </SelectItem>
                ))
              : null}
          </SelectContent>
        </Select>
      ) : null}
      {run && runFields.length === 0 ? (
        <span>
          This run&apos;s output has no number that can be charted. Another run
          may have one.
        </span>
      ) : null}
    </div>
  );
}

const CHART_HEIGHT = 160;
const CHART_PADDING_Y = 12;
const CHART_PADDING_X_PERCENT = 3;

const axisNumber = new Intl.NumberFormat(undefined, {
  notation: "compact",
  maximumSignificantDigits: 4,
});

function axisLabels(min: number, max: number): [string, string] {
  const labels: [string, string] = [
    axisNumber.format(min),
    axisNumber.format(max),
  ];
  return labels[0] === labels[1] ? [String(min), String(max)] : labels;
}

function scale(value: number, min: number, max: number): number {
  return max === min ? 0.5 : (value - min) / (max - min);
}

function ResultsChart({
  label,
  entries,
  retryBlocked,
  onRetry,
}: {
  label: string;
  entries: ReadonlyArray<ChartEntry>;
  retryBlocked: boolean;
  onRetry: (runId: string) => void;
}) {
  const values = entries.flatMap((entry) =>
    entry.kind === "point" ? [entry.value] : [],
  );
  const min = Math.min(...values);
  const max = Math.max(...values);
  const [minLabel, maxLabel] = axisLabels(min, max);
  const timed = entries.flatMap((entry) =>
    entry.finishedAt ? [{ entry, time: entry.finishedAt.getTime() }] : [],
  );
  const firstTime = timed[0]?.time ?? 0;
  const lastTime = timed[timed.length - 1]?.time ?? 0;
  const marks = timed.map(({ entry, time }) => ({
    entry,
    x: `${
      CHART_PADDING_X_PERCENT +
      scale(time, firstTime, lastTime) * (100 - 2 * CHART_PADDING_X_PERCENT)
    }%`,
    y:
      entry.kind === "point"
        ? CHART_HEIGHT -
          CHART_PADDING_Y -
          scale(entry.value, min, max) * (CHART_HEIGHT - 2 * CHART_PADDING_Y)
        : null,
  }));
  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm font-medium [overflow-wrap:anywhere]">{label}</p>
      {values.length > 0 ? (
        <figure className="flex flex-col gap-1 text-xs text-muted-foreground">
          <div className="flex gap-2">
            <div className="flex shrink-0 flex-col justify-between py-1 text-right tabular-nums">
              {max === min ? null : <span>{maxLabel}</span>}
              <span className={max === min ? "my-auto" : undefined}>
                {minLabel}
              </span>
            </div>
            <svg
              role="img"
              aria-label={`${label} by completion time`}
              width="100%"
              height={CHART_HEIGHT}
              className="min-w-0 flex-1 overflow-visible text-foreground"
            >
              <line
                x1="0"
                x2="100%"
                y1={CHART_HEIGHT}
                y2={CHART_HEIGHT}
                className="stroke-border"
              />
              {marks.slice(1).map((mark, index) => {
                const previous = marks[index];
                return previous && previous.y !== null && mark.y !== null ? (
                  <line
                    key={mark.entry.runId}
                    x1={previous.x}
                    y1={previous.y}
                    x2={mark.x}
                    y2={mark.y}
                    stroke="currentColor"
                    strokeWidth={2}
                    strokeLinecap="round"
                  />
                ) : null;
              })}
              {marks.map(({ entry, x, y }) =>
                entry.kind === "point" && y !== null ? (
                  <g key={entry.runId}>
                    <title>{`${entry.value} · ${entryTime(entry)} · ${entry.runId}`}</title>
                    <circle cx={x} cy={y} r={12} fill="transparent" />
                    <circle cx={x} cy={y} r={4} fill="currentColor" />
                  </g>
                ) : entry.kind === "gap" ? (
                  <g key={entry.runId}>
                    <title>{`${entry.reason} · ${entryTime(entry)} · ${entry.runId}`}</title>
                    <circle
                      cx={x}
                      cy={CHART_HEIGHT}
                      r={4}
                      className="fill-background stroke-muted-foreground"
                    />
                  </g>
                ) : null,
              )}
            </svg>
          </div>
          <figcaption className="flex justify-between gap-2">
            <span>{timed[0] ? entryTime(timed[0].entry) : null}</span>
            {marks.some(({ entry }) => entry.kind === "gap") ? (
              <span>Hollow circles are runs with no value</span>
            ) : null}
            <span>
              {timed.length > 1
                ? entryTime(timed[timed.length - 1]!.entry)
                : null}
            </span>
          </figcaption>
        </figure>
      ) : null}
      <ul aria-label={label} className="divide-y divide-border/50 text-sm">
        {entries.map((entry) => (
          <li
            key={entry.runId}
            className="flex flex-wrap items-center gap-x-4 gap-y-1 py-1.5"
          >
            <span className="w-40 shrink-0 text-xs text-muted-foreground">
              {entryTime(entry)}
            </span>
            <span className="min-w-32 flex-1">
              {entry.kind === "point" ? (
                <span className="tabular-nums text-foreground">
                  {entry.value}
                </span>
              ) : (
                <span className="text-muted-foreground">
                  {entry.kind === "loading" ? "Loading…" : entry.reason}
                </span>
              )}
              {entry.kind === "gap" && entry.unreadable ? (
                <Button
                  size="sm"
                  variant="link"
                  className="h-auto py-0 max-md:min-h-11"
                  aria-label={`Try again to read ${entry.runId}`}
                  disabled={retryBlocked}
                  onClick={() => onRetry(entry.runId)}
                >
                  Try again
                </Button>
              ) : null}
            </span>
            <RunLink runId={entry.runId} />
          </li>
        ))}
      </ul>
    </div>
  );
}

function entryTime({ finishedAt }: ChartEntry): string {
  return finishedAt ? compactLocalDateTime(finishedAt.toISOString()) : "—";
}

function runTimeLabel(row: WorkflowRunApiResponse): string {
  return row.finished_at
    ? `Completed ${compactLocalDateTime(row.finished_at)}`
    : "No completion time";
}

function RunLink({ runId }: { runId: string }) {
  return (
    <Link
      to={`/runs/${runId}`}
      className="inline-flex items-center font-mono text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground max-md:min-h-11"
    >
      {runId}
    </Link>
  );
}

function ResultsLoading({ children }: { children: ReactNode }) {
  return (
    <ResultsMessage>
      <ReloadIcon className="size-4 animate-spin" />
      {children}
    </ResultsMessage>
  );
}

function ResultsMessage({
  tone = "muted",
  children,
}: {
  tone?: "muted" | "error";
  children: ReactNode;
}) {
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={cn(
        "flex min-h-24 w-full items-center justify-center gap-3 p-4 text-center text-sm",
        tone === "error" ? "text-destructive-text" : "text-muted-foreground",
      )}
    >
      {children}
    </div>
  );
}
