import { type ReactNode, useEffect, useState } from "react";
import { ChevronRightIcon } from "@radix-ui/react-icons";

import { CopyButton } from "@/components/CopyButton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";

import { cn } from "@/util/utils";

import { humanizeKey } from "../../editor/panels/workflowReviewDiff";
import { isEmptyRunValue, runValueText } from "../runProjections";

export type RunDataMode = "table" | "json";

export function RunDataModeToggle({
  mode,
  onModeChange,
}: {
  mode: RunDataMode;
  onModeChange: (mode: RunDataMode) => void;
}) {
  const triggerClassName =
    "h-6 px-2 text-xs focus-visible:ring-1 focus-visible:ring-offset-0 data-[state=active]:bg-slate-elevation3 data-[state=active]:shadow-none";
  return (
    <Tabs
      value={mode}
      onValueChange={(next) => onModeChange(next === "json" ? "json" : "table")}
    >
      <TabsList aria-label="Display as" className="h-7 p-0.5">
        <TabsTrigger value="table" className={triggerClassName}>
          Table
        </TabsTrigger>
        <TabsTrigger value="json" className={triggerClassName}>
          JSON
        </TabsTrigger>
      </TabsList>
    </Tabs>
  );
}

// Rings a row or section the user was just sent to. The ring sits just outside the row, so its text keeps clear of it and nothing shifts.
export const RUN_DATA_FOCUS_CLASS =
  "relative before:pointer-events-none before:absolute before:-inset-x-2 before:inset-y-0 before:rounded-md before:ring-1 before:ring-ring before:content-['']";

export const runDataHeadingClassName = "text-sm font-medium text-foreground";

/** The one header style for every section in the Inputs and Outputs table views. */
export function RunDataHeading({
  title,
  detail,
  level = 3,
}: {
  title: ReactNode;
  detail?: ReactNode;
  level?: 3 | 4;
}) {
  const Heading = level === 3 ? "h3" : "h4";
  return (
    <Heading className={runDataHeadingClassName}>
      {title}
      {detail != null && detail !== "" ? (
        <span className="font-normal text-muted-foreground"> · {detail}</span>
      ) : null}
    </Heading>
  );
}

export function RunDataSection({
  title,
  detail,
  children,
}: {
  title: ReactNode;
  detail?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-1">
      <RunDataHeading title={title} detail={detail} />
      <div className="divide-y divide-border/50">{children}</div>
    </section>
  );
}

export type RunDataFocusPath = ReadonlyArray<string | number>;

export function RunDataRow({
  label,
  copyValue,
  focused = false,
  stacked = false,
  children,
}: {
  label: string;
  copyValue?: string | null;
  focused?: boolean;
  // The label stands above the value, for a narrow place.
  stacked?: boolean;
  children: ReactNode;
}) {
  return (
    <div
      data-focused={focused || undefined}
      className={cn(
        "flex items-start gap-3",
        stacked ? "py-3" : "py-2",
        focused && RUN_DATA_FOCUS_CLASS,
      )}
    >
      {stacked ? null : (
        <span
          className="w-36 shrink-0 truncate pt-0.5 font-mono text-xs text-muted-foreground"
          title={label}
        >
          {label}
        </span>
      )}
      <div className="min-w-0 flex-1 break-words text-sm text-foreground">
        {stacked ? (
          <div
            className="mb-1 truncate text-xs text-muted-foreground max-md:text-[13px]"
            title={label}
          >
            {humanizeKey(label)}
          </div>
        ) : null}
        {children}
      </div>
      {copyValue ? (
        <CopyButton
          value={copyValue}
          className={cn(
            "h-6 w-6 shrink-0 text-muted-foreground hover:text-foreground",
            stacked &&
              "max-md:relative max-md:after:absolute max-md:after:-inset-2",
          )}
        />
      ) : (
        <span aria-hidden className="w-6 shrink-0" />
      )}
    </div>
  );
}

export function RunDataValue({
  value,
  whole = false,
}: {
  value: unknown;
  whole?: boolean;
}) {
  const text = runValueText(value);
  if (text === null) {
    return <span className="text-muted-foreground">—</span>;
  }
  return (
    <span
      className={cn(
        !whole && "line-clamp-3",
        typeof value === "object" ? "font-mono text-xs" : "whitespace-pre-wrap",
      )}
      title={whole ? undefined : text}
    >
      {text}
    </span>
  );
}

function childEntries(value: unknown): Array<[string, unknown]> | null {
  if (Array.isArray(value)) {
    return value
      .map((item, index): [string, unknown] => [`[${index}]`, item])
      .filter(([, item]) => !isEmptyRunValue(item));
  }
  if (value !== null && typeof value === "object") {
    return Object.entries(value).filter(([, entry]) => !isEmptyRunValue(entry));
  }
  return null;
}

function childLabel(
  value: unknown,
  children: Array<[string, unknown]>,
  segment: string | number,
): string | null {
  const label =
    Array.isArray(value) && typeof segment === "number"
      ? `[${segment}]`
      : String(segment);
  return children.some(([key]) => key === label) ? label : null;
}

/**
 * A row whose nested value expands into indented child rows (collapsed by default).
 * `focusPath` opens the rows along it and rings the deepest one that exists.
 */
export function RunDataEntry({
  label,
  value,
  focusPath = null,
  stacked = false,
  copyable = true,
}: {
  label: string;
  value: unknown;
  focusPath?: RunDataFocusPath | null;
  stacked?: boolean;
  copyable?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const copyValue = copyable ? runValueText(value) : null;
  const children = childEntries(value);
  const [segment, ...rest] = focusPath ?? [];
  const focusedChild =
    children && segment !== undefined
      ? childLabel(value, children, segment)
      : null;
  useEffect(() => {
    if (focusedChild !== null) setOpen(true);
  }, [focusedChild]);
  const focused = focusPath !== null && focusedChild === null;
  if (!children || children.length === 0) {
    return (
      <RunDataRow
        label={label}
        copyValue={copyValue}
        focused={focused}
        stacked={stacked}
      >
        <RunDataValue value={value} whole={stacked} />
      </RunDataRow>
    );
  }
  const expanded = open || focusedChild !== null;
  return (
    <div>
      <RunDataRow
        label={label}
        copyValue={copyValue}
        focused={focused}
        stacked={stacked}
      >
        <button
          type="button"
          aria-expanded={expanded}
          aria-label={`${expanded ? "Collapse" : "Expand"} ${label}`}
          onClick={() => setOpen((current) => !current)}
          className={cn(
            "inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
            stacked && "max-md:min-h-10 max-md:text-[13px]",
          )}
        >
          <ChevronRightIcon
            className={cn(
              "size-3.5 transition-transform",
              expanded && "rotate-90",
            )}
          />
          {Array.isArray(value)
            ? `${children.length} ${children.length === 1 ? "item" : "items"}`
            : `${children.length} ${children.length === 1 ? "field" : "fields"}`}
        </button>
      </RunDataRow>
      {expanded ? (
        <div className="divide-y divide-border/50 border-l border-border/50 pl-4">
          {children.map(([key, child]) => (
            <RunDataEntry
              key={key}
              label={key}
              value={child}
              focusPath={key === focusedChild ? rest : null}
              stacked={stacked}
              copyable={copyable}
            />
          ))}
        </div>
      ) : null}
    </div>
  );
}
