import { useEffect, useRef, useState } from "react";
import { DownloadIcon, FileIcon } from "@radix-ui/react-icons";

import { cn } from "@/util/utils";

import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";

import {
  formatFileSize,
  isEmptyRunValue,
  outputFieldEntries,
  runErrorRows,
} from "../runProjections";
import { workflowBlockTitle } from "@/routes/workflows/editor/nodes/types";

import { type WorkflowBlockType } from "../../types/workflowTypes";
import { OverviewCodeBlock } from "./OverviewCodeBlock";
import {
  type RunDataMode,
  RunDataEntry,
  RunDataHeading,
  RunDataModeToggle,
  RunDataSection,
} from "./RunDataTable";
import {
  type PrunedOutput,
  dropEmpties,
  pruneBlockOutput,
  pruneOutputsBag,
} from "./pruneBlockOutput";

export type RunOutputFile = {
  url: string;
  filename: string;
  size?: number | null;
  refreshHref?: () => Promise<string | null>;
  retryOnly?: boolean;
};
export type RunOutputError = Record<string, unknown>;

type RunOutputsSectionProps = {
  outputs: Record<string, unknown> | null;
  extractedInformation: Record<string, unknown> | null;
  files: RunOutputFile[];
  errors: RunOutputError[];
  // Task 2.0 runs report their output on task_v2, not the run-level outputs.
  observerOutput?: Record<string, unknown> | null;
  webhookFailureReason?: string | null;
  // Block label -> block type, to title each block's outputs.
  blockTypes?: ReadonlyMap<string, WorkflowBlockType>;
  // A file picked from the run header: scrolled to and ringed briefly.
  focusedFileUrl?: string | null;
};

/**
 * The run's errors as a field among the Outputs fields — same label grammar
 * as "Extracted information" and "Run outputs", one row per error, the code
 * once. The Timeline view's failure alert is where the failure gets a card
 * and its actions; this view is the data.
 */
function RunErrorsField({ errors }: { errors: RunOutputError[] }) {
  const rows = runErrorRows(errors);
  if (rows.length === 0) {
    return null;
  }
  return (
    <section className="flex flex-col gap-1">
      <RunDataHeading
        title={
          <>
            Errors
            <span className="tabular-nums"> · {rows.length}</span>
          </>
        }
      />
      <ul className="divide-y divide-border/50">
        {rows.map((row, index) => (
          <li
            key={`${row.code ?? "error"}-${index}`}
            className="flex items-start gap-3 py-1.5 text-sm text-foreground"
          >
            {row.code ? (
              <code className="shrink-0 font-mono text-[11px] leading-5 text-destructive">
                {row.code}
              </code>
            ) : null}
            {row.message ? (
              <span className="min-w-0 whitespace-pre-wrap break-words">
                {row.message}
              </span>
            ) : null}
          </li>
        ))}
      </ul>
    </section>
  );
}

function PrunedOutputView({ output }: { output: PrunedOutput }) {
  return (
    <>
      {output.rows.map(([key, value]) => (
        <RunDataEntry key={key} label={key} value={value} />
      ))}
      {output.groups.map((group, index) => (
        <div
          key={`${group.title}-${index}`}
          className="flex flex-col gap-1 py-2"
        >
          <RunDataHeading level={4} title={group.title} detail={group.detail} />
          <div className="divide-y divide-border/50 border-l border-border/50 pl-4">
            <PrunedOutputView output={group.output} />
          </div>
        </div>
      ))}
    </>
  );
}

function hasPrunedContent(output: PrunedOutput): boolean {
  return output.rows.length + output.groups.length > 0;
}

export function RunOutputsSection({
  outputs,
  extractedInformation,
  files,
  errors,
  observerOutput = null,
  webhookFailureReason = null,
  blockTypes,
  focusedFileUrl = null,
}: RunOutputsSectionProps) {
  const [mode, setMode] = useState<RunDataMode>("table");
  const filesRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!focusedFileUrl) {
      return;
    }
    const row = Array.from(
      filesRef.current?.querySelectorAll<HTMLElement>("[data-file-url]") ?? [],
    ).find((element) => element.dataset.fileUrl === focusedFileUrl);
    row?.scrollIntoView({ block: "center" });
  }, [focusedFileUrl]);
  const hasExtracted =
    extractedInformation != null &&
    Object.values(extractedInformation).some((value) => value !== null);
  const hasErrors = runErrorRows(errors).length > 0;
  // extracted_information renders in its own section, so the remaining keys are the
  // per-block returned values.
  const outputFields = outputFieldEntries(outputs);
  const hasAnyOutput =
    hasExtracted ||
    files.length > 0 ||
    hasErrors ||
    observerOutput != null ||
    Boolean(webhookFailureReason) ||
    outputFields.length > 0;
  if (!hasAnyOutput) {
    return null;
  }

  // "code" keeps a value as-is, minus plumbing and empties.
  const extracted = pruneBlockOutput("code", extractedInformation);
  const blockSections = pruneOutputsBag(
    Object.fromEntries(outputFields),
    blockTypes,
  );
  const observer = pruneBlockOutput("code", observerOutput);
  const tableIsEmpty =
    !hasErrors &&
    !webhookFailureReason &&
    files.length === 0 &&
    !hasPrunedContent(extracted) &&
    blockSections.length === 0 &&
    !hasPrunedContent(observer);
  const jsonValue = Object.fromEntries(
    Object.entries({
      outputs,
      extracted_information:
        outputs?.extracted_information === undefined
          ? extractedInformation
          : null,
      task_v2_output: observerOutput,
      files:
        files.length > 0
          ? files.map(({ filename, url, size }) => ({ filename, url, size }))
          : null,
      errors: errors.length > 0 ? errors : null,
      webhook_failure_reason: webhookFailureReason || null,
    }).filter(([, value]) => value != null),
  );
  const jsonHasData = !isEmptyRunValue(dropEmpties(jsonValue));
  const fileRowClassName =
    "group flex w-full items-center gap-2.5 py-2 text-left text-sm text-foreground";
  return (
    <div ref={filesRef} className="flex flex-col gap-4">
      <div className="flex items-center justify-end gap-2">
        <RunDataModeToggle mode={mode} onModeChange={setMode} />
      </div>
      {mode === "json" ? (
        <OverviewCodeBlock
          value={JSON.stringify(jsonValue, null, 2)}
          maxHeight="none"
        />
      ) : (
        <div className="flex flex-col gap-10">
          {tableIsEmpty ? (
            <p className="text-sm text-muted-foreground">
              {jsonHasData
                ? "Nothing to summarize here. The JSON view has the full output."
                : "No output captured for this run"}
            </p>
          ) : null}
          <RunErrorsField errors={errors} />
          {webhookFailureReason ? (
            <section className="flex flex-col gap-1">
              <RunDataHeading title="Webhook failure reason" />
              <div className="whitespace-pre-wrap rounded-md border border-border bg-slate-elevation3 p-3 text-sm text-warning">
                {webhookFailureReason}
              </div>
            </section>
          ) : null}
          {files.length > 0 ? (
            <RunDataSection
              title={
                <>
                  Files
                  <span className="tabular-nums"> · {files.length}</span>
                </>
              }
            >
              {files.map((file) => {
                const className = cn(
                  fileRowClassName,
                  file.url === focusedFileUrl &&
                    "rounded-md ring-1 ring-inset ring-ring",
                );
                const content = (
                  <>
                    <FileIcon className="size-4 shrink-0 text-muted-foreground" />
                    <span className="min-w-0 flex-1 truncate">
                      {file.filename}
                    </span>
                    {file.size != null ? (
                      <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                        {formatFileSize(file.size)}
                      </span>
                    ) : null}
                    <DownloadIcon className="size-4 shrink-0 text-muted-foreground transition-colors group-hover:text-foreground" />
                  </>
                );
                return file.retryOnly ? (
                  <button
                    key={file.url}
                    type="button"
                    data-file-url={file.url}
                    aria-label={`Retry download for ${file.filename}`}
                    className={className}
                    onClick={() => {
                      void file.refreshHref?.().then((url) => {
                        if (url !== null) {
                          window.location.assign(url);
                        }
                      });
                    }}
                  >
                    {content}
                  </button>
                ) : (
                  <ArtifactDownloadLink
                    key={file.url}
                    href={file.url}
                    refreshHref={file.refreshHref}
                    title={file.url}
                    data-file-url={file.url}
                    aria-label={`Download ${file.filename}`}
                    className={className}
                  >
                    {content}
                  </ArtifactDownloadLink>
                );
              })}
            </RunDataSection>
          ) : null}
          {hasPrunedContent(extracted) ? (
            <RunDataSection title="Extracted information">
              <PrunedOutputView output={extracted} />
            </RunDataSection>
          ) : null}
          {blockSections.map(({ title: label, output }) => {
            const blockType = blockTypes?.get(label);
            const typeLabel = blockType ? workflowBlockTitle[blockType] : null;
            return (
              <RunDataSection key={label} title={label} detail={typeLabel}>
                <PrunedOutputView output={output} />
              </RunDataSection>
            );
          })}
          {hasPrunedContent(observer) ? (
            <RunDataSection title="Task 2.0 output">
              <PrunedOutputView output={observer} />
            </RunDataSection>
          ) : null}
        </div>
      )}
    </div>
  );
}
