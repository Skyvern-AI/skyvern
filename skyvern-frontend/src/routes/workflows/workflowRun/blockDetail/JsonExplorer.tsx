import {
  ChevronDownIcon,
  ChevronRightIcon,
  MagnifyingGlassIcon,
} from "@radix-ui/react-icons";
import { useState } from "react";

import { CopyButton } from "@/components/CopyButton";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/util/utils";
import { jsonClipboardText } from "./formatValue";

type JsonExplorerProps = {
  value: unknown;
  rootLabel?: string;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function valueMatchesSearch(value: unknown, search: string): boolean {
  if (!search) return true;
  if (Array.isArray(value)) {
    return value.some((child) => valueMatchesSearch(child, search));
  }
  if (isRecord(value)) {
    return Object.entries(value).some(
      ([key, childValue]) =>
        key.toLowerCase().includes(search) ||
        valueMatchesSearch(childValue, search),
    );
  }
  return primitivePreview(value).toLowerCase().includes(search);
}

function nodeOwnTextMatchesSearch(
  label: string,
  value: unknown,
  search: string,
) {
  if (!search) return false;
  if (label.toLowerCase().includes(search)) return true;
  if (Array.isArray(value) || isRecord(value)) return false;
  return primitivePreview(value).toLowerCase().includes(search);
}

function HighlightedText({ text, search }: { text: string; search: string }) {
  if (!search) return <>{text}</>;

  const lowerText = text.toLowerCase();
  const parts: Array<{ text: string; matched: boolean }> = [];
  let cursor = 0;
  let matchIndex = lowerText.indexOf(search, cursor);

  while (matchIndex !== -1) {
    if (matchIndex > cursor) {
      parts.push({ text: text.slice(cursor, matchIndex), matched: false });
    }
    const matchEnd = matchIndex + search.length;
    parts.push({ text: text.slice(matchIndex, matchEnd), matched: true });
    cursor = matchEnd;
    matchIndex = lowerText.indexOf(search, cursor);
  }

  if (cursor < text.length) {
    parts.push({ text: text.slice(cursor), matched: false });
  }

  return (
    <>
      {parts.map((part, index) =>
        part.matched ? (
          <mark
            key={index}
            className="rounded bg-amber-300/20 px-0.5 font-medium text-amber-800 ring-1 ring-amber-200/20 dark:text-amber-100"
          >
            {part.text}
          </mark>
        ) : (
          <span key={index}>{part.text}</span>
        ),
      )}
    </>
  );
}

function primitivePreview(value: unknown): string {
  if (typeof value === "string") return `"${value}"`;
  if (value === null) return "null";
  return String(value);
}

function truncatePreview(value: string, maxLength = 72): string {
  if (value.length <= maxLength) return value;
  return `${value.slice(0, maxLength - 1)}…`;
}

function objectPreview(value: Record<string, unknown>): string {
  const entries = Object.entries(value);
  if (entries.length === 0) return "{}";

  const preview = entries
    .slice(0, 3)
    .map(([key, childValue]) => `${key}: ${compactValuePreview(childValue)}`)
    .join(", ");
  return `{ ${preview}${entries.length > 3 ? ", ..." : ""} }`;
}

function compactValuePreview(value: unknown): string {
  if (Array.isArray(value)) {
    return `${value.length} ${value.length === 1 ? "entry" : "entries"}`;
  }
  if (isRecord(value)) return objectPreview(value);
  return primitivePreview(value);
}

function expandablePreview(value: unknown, childCount: number): string {
  if (Array.isArray(value)) {
    const preview = value
      .slice(0, 3)
      .map((child) => compactValuePreview(child))
      .join(", ");
    return truncatePreview(
      `${childCount} ${childCount === 1 ? "entry" : "entries"}${preview ? ` [${preview}]` : ""}`,
    );
  }

  if (isRecord(value)) {
    if (childCount === 0) return "{}";
    const preview = Object.entries(value)
      .slice(0, 3)
      .map(([key, childValue]) => `${key}: ${compactValuePreview(childValue)}`)
      .join(", ");
    return truncatePreview(`{ ${preview}${childCount > 3 ? ", ..." : ""} }`);
  }

  return compactValuePreview(value);
}

function JsonNode({
  label,
  value,
  path,
  search,
  expanded,
  onToggle,
}: {
  label: string;
  value: unknown;
  path: string;
  search: string;
  expanded: ReadonlySet<string>;
  onToggle: (path: string) => void;
}) {
  const isArray = Array.isArray(value);
  const isObject = isRecord(value);
  const isExpandable = isArray || isObject;
  const children = isArray
    ? value.map((child, index) => [String(index), child] as const)
    : isObject
      ? Object.entries(value)
      : [];
  const hasSearch = search.length > 0;
  const ownMatches = nodeOwnTextMatchesSearch(label, value, search);
  const descendantMatches =
    (isArray || isObject) && valueMatchesSearch(value, search);
  const matches = ownMatches || descendantMatches;
  if (hasSearch && !matches) return null;

  const isOpen = hasSearch || expanded.has(path);
  const childCount = children.length;
  const copyButton = (
    // The path keeps accessible names unique when the same key repeats at
    // different depths (e.g. two "id" fields).
    <CopyButton
      value={() => jsonClipboardText(value)}
      ariaLabel={`Copy ${path === "$" ? label : path.slice(2)}`}
      className="h-4 w-4 shrink-0 text-muted-foreground opacity-0 transition-opacity hover:text-foreground focus-visible:opacity-100 group-hover/jsonnode:opacity-100 [&_svg]:size-3"
    />
  );

  if (!isExpandable) {
    return (
      <div className="group/jsonnode flex min-w-0 items-start gap-1 py-0.5 text-xs">
        <span className="size-3.5 shrink-0" aria-hidden="true" />
        <span className="shrink-0 text-muted-foreground dark:text-slate-500">
          <HighlightedText text={label} search={search} />
        </span>
        <span className="min-w-0 break-words font-mono text-tertiary-foreground">
          <HighlightedText text={primitivePreview(value)} search={search} />
        </span>
        {copyButton}
      </div>
    );
  }

  return (
    <div className="min-w-0 text-xs">
      <div className="group/jsonnode flex min-w-0 items-center gap-1">
        <button
          type="button"
          onClick={() => onToggle(path)}
          className="flex min-w-0 flex-1 cursor-pointer items-center gap-1 rounded py-0.5 text-left outline-none hover:bg-muted/60 focus-visible:ring-1 focus-visible:ring-foreground/40"
        >
          {isOpen ? (
            <ChevronDownIcon className="size-3.5 shrink-0 text-muted-foreground dark:text-slate-500" />
          ) : (
            <ChevronRightIcon className="size-3.5 shrink-0 text-muted-foreground dark:text-slate-500" />
          )}
          <span className="shrink-0 text-muted-foreground">
            <HighlightedText text={label} search={search} />
          </span>
          {!isOpen && (
            <span className="min-w-0 truncate font-mono text-tertiary-foreground">
              {expandablePreview(value, childCount)}
            </span>
          )}
        </button>
        {copyButton}
      </div>
      {isOpen && (
        <div className="ml-4 border-l border-border pl-3">
          {children.map(([childKey, childValue]) => (
            <JsonNode
              key={`${path}.${childKey}`}
              label={isArray ? `[${childKey}]` : childKey}
              value={childValue}
              path={`${path}.${childKey}`}
              search={search}
              expanded={expanded}
              onToggle={onToggle}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function JsonExplorer({ value, rootLabel = "value" }: JsonExplorerProps) {
  const [search, setSearch] = useState("");
  // The field is behind a corner toggle, like the code block's find: a view
  // with n explorers would otherwise stack n search inputs.
  const [searchOpen, setSearchOpen] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set(["$"]));
  const normalizedSearch = search.trim().toLowerCase();
  const rootIsExpandable = Array.isArray(value) || isRecord(value);

  function toggle(path: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(path)) {
        next.delete(path);
      } else {
        next.add(path);
      }
      return next;
    });
  }

  return (
    <div className="relative space-y-2 rounded bg-slate-elevation1 p-2">
      {rootIsExpandable && (
        <Button
          size="icon"
          variant="ghost"
          aria-label="Search JSON"
          aria-pressed={searchOpen}
          className="absolute right-2 top-2 z-10 h-7 w-7 bg-slate-elevation3/80 text-muted-foreground backdrop-blur hover:bg-slate-elevation4 hover:text-foreground"
          onClick={() => {
            setSearchOpen((open) => !open);
            if (searchOpen) {
              setSearch("");
            }
          }}
        >
          <MagnifyingGlassIcon />
        </Button>
      )}
      {rootIsExpandable && searchOpen && (
        <Input
          autoFocus
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder="Search JSON"
          className="h-7 border-border bg-slate-elevation2 pr-9 text-xs"
        />
      )}
      <div
        className={cn(
          "max-h-80 overflow-auto rounded bg-slate-elevation2 p-2",
          rootIsExpandable && "pr-9",
        )}
      >
        <JsonNode
          label={rootLabel}
          value={value}
          path="$"
          search={normalizedSearch}
          expanded={expanded}
          onToggle={toggle}
        />
      </div>
    </div>
  );
}

export { JsonExplorer };
