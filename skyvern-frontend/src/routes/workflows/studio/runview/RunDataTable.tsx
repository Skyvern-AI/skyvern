import { type ReactNode, useState } from "react";
import { ChevronRightIcon } from "@radix-ui/react-icons";

import { CopyButton } from "@/components/CopyButton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";

import { cn } from "@/util/utils";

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

export function RunDataRow({
  label,
  copyValue,
  children,
}: {
  label: string;
  copyValue?: string | null;
  children: ReactNode;
}) {
  return (
    <div className="flex items-start gap-3 py-2">
      <span
        className="w-36 shrink-0 truncate pt-0.5 font-mono text-xs text-muted-foreground"
        title={label}
      >
        {label}
      </span>
      <div className="min-w-0 flex-1 break-words text-sm text-foreground">
        {children}
      </div>
      {copyValue ? (
        <CopyButton
          value={copyValue}
          className="h-6 w-6 shrink-0 text-muted-foreground hover:text-foreground"
        />
      ) : (
        <span aria-hidden className="w-6 shrink-0" />
      )}
    </div>
  );
}

export function RunDataValue({ value }: { value: unknown }) {
  const text = runValueText(value);
  if (text === null) {
    return <span className="text-muted-foreground">—</span>;
  }
  return (
    <span
      className={
        typeof value === "object"
          ? "line-clamp-3 font-mono text-xs"
          : "line-clamp-3 whitespace-pre-wrap"
      }
      title={text}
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

/** A row whose nested value expands into indented child rows (collapsed by default). */
export function RunDataEntry({
  label,
  value,
}: {
  label: string;
  value: unknown;
}) {
  const [open, setOpen] = useState(false);
  const children = childEntries(value);
  if (!children || children.length === 0) {
    return (
      <RunDataRow label={label} copyValue={runValueText(value)}>
        <RunDataValue value={value} />
      </RunDataRow>
    );
  }
  return (
    <div>
      <RunDataRow label={label} copyValue={runValueText(value)}>
        <button
          type="button"
          aria-expanded={open}
          aria-label={`${open ? "Collapse" : "Expand"} ${label}`}
          onClick={() => setOpen((current) => !current)}
          className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <ChevronRightIcon
            className={cn("size-3.5 transition-transform", open && "rotate-90")}
          />
          {Array.isArray(value)
            ? `${children.length} ${children.length === 1 ? "item" : "items"}`
            : `${children.length} ${children.length === 1 ? "field" : "fields"}`}
        </button>
      </RunDataRow>
      {open ? (
        <div className="divide-y divide-border/50 border-l border-border/50 pl-4">
          {children.map(([key, child]) => (
            <RunDataEntry key={key} label={key} value={child} />
          ))}
        </div>
      ) : null}
    </div>
  );
}
