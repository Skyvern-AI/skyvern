import {
  CheckIcon,
  DownloadIcon,
  ExternalLinkIcon,
  FileIcon,
  OpenInNewWindowIcon,
} from "@radix-ui/react-icons";
import { Fragment, type ReactNode, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { artifactIdFromContentUrl, freshArtifactUrl } from "@/api/artifactUrls";
import { type ActionsApiResponse, Status } from "@/api/types";
import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";
import { buttonVariants } from "@/components/ui/button-variants";
import { Button } from "@/components/ui/button";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useVisibleOnce } from "@/hooks/useVisibleOnce";
import {
  type StreamDiagnostic,
  StreamStatusPanel,
} from "@/routes/streaming/StreamDiagnostics";
import { useRunViewStore } from "@/store/RunViewStore";
import { cn } from "@/util/utils";

import { getExcelStyleLetter } from "../../editor/nodes/ConditionalNode/branchDisplayUtils";
import type { WorkflowBlock } from "../../types/workflowTypes";
import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../../types/workflowRunTypes";
import {
  isRunDownloadFallbackUrl,
  unexpiredRunDownloadUrl,
} from "../../workflowRun/blockDownloadedFiles";
import { StatusDot } from "../../workflowRun/StatusDot";
import {
  formatFileSize,
  isEmptyRunValue,
  runValueText,
} from "../runProjections";
import {
  AMOUNT,
  type BlockView,
  DATE,
  type PagedFile,
  type ResultEmail,
  type ResultFile,
  type ResultPart,
  type ResultRow,
  type SheetResult,
} from "./blockResult";
import type { ResultFrame } from "./blockViews";
import { holdsDots } from "./filledPdf";
import { LargeResult } from "./LargeResult";
import { CutNote, ListEnd } from "./resultRows";
import { useDrawnRows } from "./useDrawnRows";
import { FailedScript } from "./ScriptView";
import { OverviewCodeBlock } from "./OverviewCodeBlock";
import { marksOn } from "./pageMarks";
import { RunDataEntry, RunDataHeading } from "./RunDataTable";
import { ShowValues } from "./ShowValues";
import { type FilePage, useFilePages } from "./useFilePages";
import { StepFailure } from "./StepFailure";

export type BlockInPane = {
  children: Array<WorkflowRunTimelineItem>;
  definition: WorkflowBlock | null;
  next: Array<WorkflowRunBlock>;
  firstBrowserStep?: boolean;
  runStartedAt?: string | null;
  block: WorkflowRunBlock;
  frame?: ResultFrame;
  action?: ActionsApiResponse;
  loginId?: string;
  script?: string;
  // Null for a block that still runs, or that was skipped or canceled.
  view: BlockView | null;
  pages: "loading" | "drawn" | "none" | "closed";
  runOver: boolean;
  // The agent has an input marked Redacted, or one above it has a marked input, whose value an address can hold.
  hidesAddress: boolean;
  // The agent or one above it has an input marked Redacted or Secret, whose value a file can hold.
  hidesFiles: boolean;
};

/** Whether an element is on the screen now, and not scrolled away in a box around it. */
function useOnScreen() {
  const [element, setElement] = useState<HTMLElement | null>(null);
  const [onScreen, setOnScreen] = useState(true);
  useEffect(() => {
    if (!element || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) setOnScreen(entry.isIntersecting);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [element]);
  return { ref: setElement, onScreen };
}

/** Fades a table out on each side where it goes on. A mask on the scroller would fade the buttons around the table, too. */
function EdgeFades({ small }: { small: boolean }) {
  const table = useOnScreen();
  const leftEdge = useOnScreen();
  const rightEdge = useOnScreen();
  const fade = cn(
    "sticky w-10 to-transparent",
    small ? "from-slate-elevation3" : "from-slate-elevation1",
    !table.onScreen && "invisible",
  );
  return (
    <div
      ref={table.ref}
      aria-hidden
      className="pointer-events-none absolute inset-0 flex justify-between"
    >
      <div ref={leftEdge.ref} className="absolute inset-y-0 left-0 w-0.5" />
      <div ref={rightEdge.ref} className="absolute inset-y-0 right-0 w-0.5" />
      <div
        className={cn(
          fade,
          "left-0 bg-gradient-to-r",
          leftEdge.onScreen && "invisible",
        )}
      />
      <div
        className={cn(
          fade,
          "right-0 bg-gradient-to-l",
          rightEdge.onScreen && "invisible",
        )}
      />
    </div>
  );
}

const LONGEST_LINE = 24;

/** A text in a narrow column breaks once at most, between two words, so that no name and no number is cut. */
function NarrowText({ text }: { text: string }) {
  const middle = Math.floor(text.length / 2);
  const before = text.lastIndexOf(" ", middle);
  const after = text.indexOf(" ", middle);
  const space =
    before < 0 || (after >= 0 && after - middle < middle - before)
      ? after
      : before;
  const lines =
    space < 0 ? [text] : [text.slice(0, space), text.slice(space + 1)];
  if (lines.some((line) => line.length > LONGEST_LINE)) {
    return (
      <span className="line-clamp-2 min-w-[20ch] [overflow-wrap:anywhere]">
        {text}
      </span>
    );
  }
  return (
    <>
      {lines.map((line, index) => (
        <Fragment key={index}>
          {index > 0 ? " " : null}
          <span className="whitespace-nowrap">{line}</span>
        </Fragment>
      ))}
    </>
  );
}

export function SheetTable({
  sheet: {
    added,
    columnCount: width,
    columns,
    firstColumn,
    firstRow,
    hasHeader,
    rowAt,
    rowCount,
    total,
  },
  small,
}: {
  sheet: SheetResult;
  small: boolean;
}) {
  const { limit, drawMore } = useDrawnRows(width);
  const indexes = Array.from({ length: width }, (_, index) => index);
  const drawnRows = Array.from(
    { length: Math.min(limit, rowCount) },
    (_, index) => rowAt(index),
  );
  const cell = small
    ? "border border-border"
    : "max-w-[280px] truncate border border-border";
  const edge = cn(
    cell,
    "bg-slate-elevation3 px-1 text-center text-xs font-normal tabular-nums text-muted-foreground max-md:text-[13px]",
  );
  const numberWidth = small ? 24 : 40;
  return (
    // As wide as the table, so ListEnd is also reached after a scroll sideways.
    <div className="relative min-w-min">
      <table
        className={cn(
          "w-full border-collapse",
          small ? "text-xs max-md:text-[13px]" : "text-sm",
        )}
        style={{ maxWidth: numberWidth + width * 280 }}
      >
        <colgroup>
          <col style={{ width: numberWidth }} />
          {/* Equal shares. A column with a longer text takes more. */}
          {!small &&
            indexes.map((index) => (
              <col key={index} style={{ width: `${100 / width}%` }} />
            ))}
        </colgroup>
        <thead>
          <tr>
            <th className={cn(edge, "py-1")} aria-label="Row" />
            {indexes.map((index) => {
              const name =
                columns?.[index] ??
                getExcelStyleLetter(firstColumn - 1 + index);
              return (
                <th
                  key={index}
                  scope="col"
                  className={cn(edge, "py-1")}
                  title={name}
                >
                  {small ? <NarrowText text={name} /> : name}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {drawnRows.map((row, rowIndex) => (
            <tr
              key={rowIndex}
              className={cn(
                added && "bg-success/15",
                hasHeader && rowIndex === 0 && "font-semibold",
              )}
            >
              <th scope="row" className={edge}>
                {added ? "+ " : null}
                {firstRow === null ? null : firstRow + rowIndex}
              </th>
              {indexes.map((index) => {
                const text = runValueText(row[index]) ?? "";
                const amount = AMOUNT.test(text);
                const whole = small && (amount || DATE.test(text));
                return (
                  <td
                    key={index}
                    className={cn(
                      cell,
                      "text-foreground",
                      small ? "px-1 py-1" : "px-3 py-2",
                      amount && "text-right tabular-nums",
                      whole && "whitespace-nowrap",
                    )}
                    title={text}
                  >
                    {small && !whole ? <NarrowText text={text} /> : text}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {rowCount > limit ? (
        <ListEnd key={limit} onReached={drawMore} />
      ) : (
        <CutNote shown={rowCount - (hasHeader ? 1 : 0)} total={total} />
      )}
      <EdgeFades small={small} />
    </div>
  );
}

export function Files({
  large = false,
  files,
  blockId,
}: {
  large?: boolean;
  files: Array<ResultFile>;
  blockId: string;
}) {
  const credentialGetter = useCredentialGetter();
  // The server renews the address of a run's own download only for the block that made it.
  const renewed = async (href: string) =>
    unexpiredRunDownloadUrl(
      await freshArtifactUrl(credentialGetter, href, blockId),
    );
  return (
    <ul className="divide-y divide-border">
      {files.map(({ href, name, note, size }, index) => (
        <li
          key={index}
          className={cn(
            "flex items-center gap-2.5 py-2 text-sm",
            large && "py-3 text-base",
          )}
        >
          <FileIcon className="size-4 shrink-0 text-muted-foreground" />
          <div className="min-w-0 flex-1">
            <div className="truncate text-foreground" title={name}>
              {name}
            </div>
            {note ? (
              <div
                className="truncate text-xs text-muted-foreground max-md:text-[13px]"
                title={note}
              >
                {note}
              </div>
            ) : null}
          </div>
          {size === null ? null : (
            <span className="shrink-0 text-xs tabular-nums text-muted-foreground max-md:text-[13px]">
              {formatFileSize(size)}
            </span>
          )}
          {href ? (
            <ArtifactDownloadLink
              href={href}
              refreshHref={
                isRunDownloadFallbackUrl(href) ? () => renewed(href) : undefined
              }
              target={artifactIdFromContentUrl(href) ? undefined : "_blank"}
              rel="noreferrer"
              aria-label={`Download ${name}`}
              title={`Download ${name}`}
              className={
                large
                  ? buttonVariants({
                      variant: "secondary",
                      size: "sm",
                      className: "shrink-0 gap-1.5 max-md:size-11 max-md:px-0",
                    })
                  : "shrink-0 rounded p-1 text-muted-foreground transition-colors hover:bg-slate-elevation4 hover:text-foreground max-md:p-3"
              }
            >
              <DownloadIcon className="size-4" />
              {large ? <span className="max-md:hidden">Download</span> : null}
            </ArtifactDownloadLink>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

function EmailBody({
  email: { body, html },
  small,
}: {
  email: ResultEmail;
  small: boolean;
}) {
  if (body === undefined) return null;
  if (body === null) {
    return (
      <p className="text-sm text-muted-foreground">
        The text as it was sent is not saved with this run.
      </p>
    );
  }
  return html ? (
    // The empty sandbox lets the email run no script and reach nothing of this page.
    <iframe
      sandbox=""
      srcDoc={body}
      title="The email as it was sent"
      className={cn(
        "w-full rounded-md border border-border bg-white",
        small ? "h-48" : "h-[480px]",
      )}
    />
  ) : (
    <p className="whitespace-pre-wrap break-words text-sm text-foreground">
      {body}
    </p>
  );
}

function Email({
  email,
  small,
  blockId,
}: {
  email: ResultEmail;
  small: boolean;
  blockId: string;
}) {
  const people = [
    ["To", email.to],
    ["Cc", email.cc],
    ["Bcc", email.bcc],
  ] as const;
  return (
    <article className="max-w-[640px] space-y-3">
      <h3
        className={cn(
          "break-words font-medium text-foreground",
          small ? "text-sm" : "text-lg",
        )}
      >
        {email.subject ?? "No subject"}
      </h3>
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
        {people.map(([label, addresses]) =>
          addresses.length > 0 ? (
            <div key={label} className="contents">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="break-words text-foreground">
                {addresses.join(", ")}
              </dd>
            </div>
          ) : null,
        )}
      </dl>
      <EmailBody email={email} small={small} />
      {email.attachments.length > 0 ? (
        <Files
          blockId={blockId}
          files={email.attachments.map((name) => ({
            name,
            size: null,
            note: null,
            href: null,
          }))}
        />
      ) : null}
    </article>
  );
}

const ROW_TITLE_CLASS = "break-words text-left text-sm text-foreground";
// A finger gets the whole height of the row.
const ROW_LINK_CLASS =
  "hover:underline max-md:relative max-md:after:absolute max-md:after:inset-x-0 max-md:after:-inset-y-2.5";

function RowTitle({
  row: { chosen, href, iteration, title },
  blockId,
}: {
  row: ResultRow;
  blockId: string;
}) {
  const pinFrame = useRunViewStore((state) => state.pinFrame);
  if (iteration !== undefined) {
    return (
      <button
        type="button"
        onClick={() => pinFrame(blockId, iteration)}
        className={cn(
          ROW_TITLE_CLASS,
          ROW_LINK_CLASS,
          "block rounded leading-5 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
        )}
      >
        {title}
      </button>
    );
  }
  if (href) {
    return (
      <a
        href={href}
        target="_blank"
        rel="noreferrer"
        className={cn(ROW_TITLE_CLASS, ROW_LINK_CLASS, "block")}
      >
        {title}
      </a>
    );
  }
  return (
    <div className={cn(ROW_TITLE_CLASS, chosen && "font-medium")}>{title}</div>
  );
}

function Rows({
  rows,
  total,
  blockId,
}: {
  rows: Array<ResultRow>;
  total: number;
  blockId: string;
}) {
  const { limit, drawMore } = useDrawnRows();
  const leadWidth = Math.min(
    18,
    rows.reduce((widest, { lead }) => Math.max(widest, lead?.length ?? 0), 0),
  );
  const isChoice = rows.some(({ chosen }) => chosen !== undefined);
  return (
    <>
      <ul className="divide-y divide-border">
        {rows.slice(0, limit).map((row, index) => (
          <li key={index} className="flex items-start gap-3 py-2.5">
            {isChoice ? (
              <span className="flex h-5 w-4 shrink-0 items-center">
                {row.chosen ? (
                  <CheckIcon aria-label="Chosen" className="text-success" />
                ) : null}
              </span>
            ) : null}
            {row.status ? (
              <span className="flex h-5 shrink-0 items-center">
                <StatusDot status={row.status} isFinalized />
              </span>
            ) : null}
            {leadWidth > 0 ? (
              <span
                className="shrink-0 truncate text-xs leading-5 text-muted-foreground max-md:text-[13px]"
                style={{ width: `${leadWidth}ch` }}
                title={row.lead ?? undefined}
              >
                {row.lead}
              </span>
            ) : null}
            <div className="min-w-0 flex-1">
              <RowTitle row={row} blockId={blockId} />
              {row.text ? (
                <div
                  className="mt-0.5 line-clamp-2 break-words text-xs text-muted-foreground max-md:text-[13px]"
                  title={row.text}
                >
                  {row.text}
                </div>
              ) : null}
            </div>
            {row.side ? (
              <span className="shrink-0 text-xs leading-5 text-muted-foreground max-md:text-[13px]">
                {row.side}
              </span>
            ) : null}
          </li>
        ))}
      </ul>
      {rows.length > limit ? (
        <ListEnd key={limit} onReached={drawMore} />
      ) : (
        <CutNote shown={rows.length} total={total} />
      )}
    </>
  );
}

function PartBody({
  part,
  small,
  dotted,
  blockId,
}: {
  part: ResultPart;
  small: boolean;
  dotted: boolean;
  blockId: string;
}) {
  switch (part.kind) {
    case "values":
      return (
        <>
          <div className="divide-y divide-border">
            {part.values.map(([key, value]) => (
              <RunDataEntry
                key={key}
                stacked
                label={key}
                value={value}
                copyable={!(dotted || part.withSecret) || !holdsDots(value)}
              />
            ))}
          </div>
          <CutNote shown={part.values.length} total={part.total} />
        </>
      );
    case "text":
      return (
        <p className="max-w-3xl whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
          {part.text}
        </p>
      );
    case "code":
      return (
        <OverviewCodeBlock
          value={part.code}
          language={part.language}
          firstLine={part.firstLine}
          maxHeight={small ? "220px" : "none"}
        />
      );
    case "sheet":
      return <SheetTable sheet={part.sheet} small={small} />;
    case "files":
      return <Files files={part.files} blockId={blockId} />;
    case "email":
      return <Email email={part.email} small={small} blockId={blockId} />;
    case "rows":
      return <Rows rows={part.rows} total={part.total} blockId={blockId} />;
  }
}

export function ResultParts({
  parts,
  blockId,
  small = false,
  dotted = false,
}: {
  parts: Array<ResultPart>;
  blockId: string;
  small?: boolean;
  dotted?: boolean;
}) {
  return (
    <div className="space-y-4">
      {parts.map((part, index) => (
        <section key={index}>
          {part.label ? (
            <h4 className="mb-1 text-xs text-muted-foreground max-md:text-[13px]">
              {part.label}
            </h4>
          ) : null}
          <PartBody
            part={part}
            small={small}
            dotted={dotted}
            blockId={blockId}
          />
        </section>
      ))}
    </div>
  );
}

export function ResultLink({
  link: { href, label },
}: {
  link: NonNullable<BlockView["link"]>;
}) {
  const link = href.startsWith("/") ? (
    <Link to={href}>
      <OpenInNewWindowIcon className="size-3.5" />
      {label}
    </Link>
  ) : (
    <a href={href} target="_blank" rel="noreferrer">
      <ExternalLinkIcon className="size-3.5" />
      {label}
    </a>
  );
  return (
    <Button
      asChild
      size="sm"
      variant="secondary"
      className="h-7 w-fit shrink-0 gap-1.5 px-2 max-md:h-10 max-md:px-3"
    >
      {link}
    </Button>
  );
}

function PagePicture({
  page: { height, image, page, width, words },
  file: { marks, name },
}: {
  page: FilePage;
  file: PagedFile;
}) {
  const boxes = useMemo(() => marksOn(words, marks ?? []), [words, marks]);
  return (
    <div
      className="relative overflow-hidden border border-border bg-white"
      style={{ aspectRatio: `${width} / ${height}` }}
    >
      <img
        src={image}
        alt={`Page ${page} of ${name ?? "the file"}`}
        className="size-full"
      />
      {boxes.map(({ left, top, right, bottom }) => (
        <span
          key={`${left} ${top} ${right} ${bottom}`}
          aria-hidden
          className={cn(
            "absolute before:absolute before:rounded-[3px] before:border-blue-600",
            // Around small text a wide box would cover the words beside it.
            (bottom - top) / width < 0.02
              ? "before:-inset-0.5 before:border"
              : "before:-inset-[5px] before:border-2 before:shadow-[0_0_0_1px_white]",
          )}
          style={{
            left: `${(left / width) * 100}%`,
            top: `${(top / height) * 100}%`,
            width: `${((right - left) / width) * 100}%`,
            height: `${((bottom - top) / height) * 100}%`,
          }}
        />
      ))}
    </div>
  );
}

/** The pages of one file. It starts to load when it scrolls into view. */
export function FilePages({
  file,
  named,
}: {
  file: PagedFile;
  named: boolean;
}) {
  const { ref, visible } = useVisibleOnce<HTMLDivElement>();
  const {
    data,
    fetchNextPage,
    hasNextPage,
    isError,
    isFetchNextPageError,
    isPending,
  } = useFilePages(visible ? file.path : null);
  const batches = data?.pages ?? [];
  const pages = batches.flatMap((batch) => batch.pages);
  return (
    <div ref={ref} className="space-y-3">
      {named ? <RunDataHeading title={file.name} level={4} /> : null}
      {pages.map((page) => (
        <PagePicture key={page.page} page={page} file={file} />
      ))}
      {isFetchNextPageError ? (
        <div className="flex items-center gap-3 text-sm text-muted-foreground">
          The next pages could not be loaded.
          <Button
            size="sm"
            variant="secondary"
            className="h-7 px-2 max-md:h-10 max-md:px-3"
            onClick={() => void fetchNextPage()}
          >
            Try again
          </Button>
        </div>
      ) : hasNextPage ? (
        <ListEnd key={batches.length} onReached={fetchNextPage} />
      ) : pages.length === 0 && (isError || !isPending) ? (
        <p className="text-sm text-muted-foreground">
          The pages of this file cannot be shown.
        </p>
      ) : null}
    </div>
  );
}

// As high as the place that is left, so that one whole page is in view.
export function PagesColumn({ files }: { files: Array<PagedFile> }) {
  const { data } = useFilePages(files[0]?.path ?? null);
  const first = data?.pages[0]?.pages[0];
  if (!first) return null;
  return (
    <div className="flex min-h-0 flex-1 justify-center [container-type:size]">
      <div
        className="max-h-full shrink-0 space-y-6 overflow-y-auto"
        style={{
          width: `min(100cqw, calc(100cqh * ${first.width / first.height}))`,
        }}
      >
        {files.map((file) => (
          <FilePages key={file.path} file={file} named={files.length > 1} />
        ))}
      </div>
    </div>
  );
}

function stateOf({
  block: { description, status },
  runOver,
}: BlockInPane): StreamDiagnostic {
  if (status === Status.Skipped) return { title: "Skipped" };
  if (status === Status.Canceled) return { title: "Canceled" };
  if (runOver) {
    return { title: status === null ? "Did not run" : "Did not finish" };
  }
  return {
    title: "Running",
    detail: description ?? undefined,
    pending: true,
  };
}

const STATE_CLASS = "rounded-none bg-transparent dark:bg-transparent";

/** The run's banner leaves the reason out while the pane states it, so it is never cut here. */
function ReasonLine({
  status,
  sentence,
  children,
}: {
  status: Status | null;
  sentence: string;
  children?: ReactNode;
}) {
  return (
    <div className="flex shrink-0 items-start gap-2">
      <span className="flex h-7 items-center">
        <StatusDot status={status} isFinalized />
      </span>
      <p className="max-h-40 min-w-0 flex-1 overflow-y-auto whitespace-pre-wrap break-words py-1 text-sm font-medium text-foreground">
        {sentence}
      </p>
      {children}
    </div>
  );
}

function TopLine({
  text,
  children,
}: {
  text: string | null;
  children?: ReactNode;
}) {
  if (!text && !children) return null;
  return (
    <div className="flex min-h-7 shrink-0 items-center gap-2">
      <p
        title={text ?? undefined}
        className="min-w-0 flex-1 truncate text-sm font-medium text-foreground max-[719px]:line-clamp-2 max-[719px]:whitespace-normal"
      >
        {text}
      </p>
      {children}
    </div>
  );
}

/** The big pane of a block that made something else than a page in the browser. What happened stands in the card. */
export function BlockResultPane({ result }: { result: BlockInPane }) {
  const { block, view, pages } = result;
  const blockId = block.workflow_run_block_id;
  if (!view) {
    return (
      <StreamStatusPanel className={STATE_CLASS} diagnostic={stateOf(result)} />
    );
  }
  const { frame, script } = result;
  if (frame?.empty && (view.failed || "value" in view)) {
    const files = view.made.flatMap((part) =>
      part.kind === "files" ? part.files : [],
    );
    if (!view.failed && isEmptyRunValue(view.value) && !files.length) {
      return (
        <StreamStatusPanel
          className={STATE_CLASS}
          diagnostic={{ title: frame.empty }}
        />
      );
    }
    return (
      <div
        className={cn(
          "flex size-full min-w-0 flex-col overflow-auto p-6",
          view.failed ? "gap-5" : "gap-7",
        )}
      >
        {view.failed ? (
          frame.script ? (
            <FailedScript
              block={block}
              sentence={view.sentence}
              detail={view.detail}
              script={script}
            />
          ) : (
            <StepFailure
              status={block.status}
              reason={view.sentence}
              detail={view.detail}
            />
          )
        ) : (
          <LargeResult value={view.value} />
        )}
        {files.length ? (
          <div
            className={cn(
              "shrink-0",
              !view.failed && "[&>ul>li:first-child]:pt-0",
            )}
          >
            <Files large files={files} blockId={blockId} />
          </div>
        ) : null}
      </div>
    );
  }
  const [file] = view.pages;
  if (file && pages === "loading") {
    return (
      <StreamStatusPanel
        className={STATE_CLASS}
        diagnostic={{
          title: `Opening ${file.name ?? "the file"}`,
          pending: true,
        }}
      />
    );
  }
  if (file && pages === "drawn") {
    return (
      <div className="flex size-full min-w-0 flex-col gap-3 px-6 pb-5 pt-3">
        <TopLine text={view.pages.length === 1 ? file.name : null} />
        <PagesColumn files={view.pages} />
      </div>
    );
  }
  const link = view.link ? <ResultLink link={view.link} /> : null;
  const { detail, dotted, failed, given, made, name, sentence } = view;
  if (!failed && given.length + made.length === 0) {
    return (
      <StreamStatusPanel
        className={STATE_CLASS}
        diagnostic={{ title: sentence, detail: detail ?? undefined }}
      >
        {link}
      </StreamStatusPanel>
    );
  }
  const both = given.length > 0 && made.length > 0;
  const buttons = dotted ? (
    <>
      <ShowValues blockId={blockId} />
      {link}
    </>
  ) : (
    link
  );
  return (
    <div className="flex size-full min-w-0 flex-col gap-3 px-6 pb-5 pt-3">
      {failed ? (
        <ReasonLine status={block.status} sentence={sentence}>
          {buttons}
        </ReasonLine>
      ) : (
        <TopLine text={name}>{buttons}</TopLine>
      )}
      <div className="min-h-0 flex-1 space-y-4 overflow-auto">
        {failed && detail ? (
          <p className="max-w-3xl whitespace-pre-wrap break-words text-sm text-muted-foreground">
            {detail}
          </p>
        ) : null}
        {given.length > 0 ? (
          <div className="space-y-1">
            <RunDataHeading title="What went in" />
            <ResultParts parts={given} blockId={blockId} />
          </div>
        ) : null}
        {made.length > 0 ? (
          <div className="space-y-1">
            {both ? <RunDataHeading title="What came out" /> : null}
            <ResultParts parts={made} dotted={dotted} blockId={blockId} />
          </div>
        ) : null}
      </div>
    </div>
  );
}
