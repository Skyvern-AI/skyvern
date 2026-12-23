import { ExternalLinkIcon } from "@radix-ui/react-icons";
import { useRef, useState } from "react";

import {
  Popover,
  PopoverAnchor,
  PopoverContent,
} from "@/components/ui/popover";
import { Skeleton } from "@/components/ui/skeleton";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { useGmailLabels, type GmailLabelChoice } from "@/hooks/useGmailLabels";
import { useWorkflowFieldsReadOnly } from "@/routes/workflows/editor/WorkflowScopeContext";
import { isReconnectRequired } from "@/util/googleSheetsErrors";
import { isTemplateExpression } from "@/util/googleSheetsUrl";
import { TemplateExpressionRow } from "./TemplateExpressionRow";

type Props = {
  nodeId: string;
  name: string;
  ariaLabel: string;
  credentialId: string;
  value: string;
  placeholder?: string;
  disabled?: boolean;
  // false for a field that the server only accepts as plain text.
  allowTemplate?: boolean;
  isHidden?: (choice: GmailLabelChoice) => boolean;
  onChange: (value: string) => void;
};

function GmailLabelCombobox({
  nodeId,
  name,
  ariaLabel,
  credentialId,
  value,
  placeholder,
  disabled = false,
  allowTemplate = true,
  isHidden,
  onChange,
}: Props) {
  const [isOpen, setIsOpen] = useState(false);
  const [templateMode, setTemplateMode] = useState(false);
  const anchorRef = useRef<HTMLDivElement>(null);
  const readOnly = useWorkflowFieldsReadOnly();
  const hasTemplate = isTemplateExpression(value);
  const canPick = !disabled && !readOnly && !templateMode && !hasTemplate;
  // A list left open while hidden would appear by itself once picking is possible again.
  if (isOpen && !canPick) {
    setIsOpen(false);
  }

  return (
    <Popover open={isOpen && canPick} onOpenChange={setIsOpen}>
      <PopoverAnchor asChild>
        <div
          ref={anchorRef}
          className="relative"
          // Saved edits arrive after a delay, even after leaving the field, so typing opens the list and onChange does not.
          onInput={() => setIsOpen(true)}
        >
          <WorkflowBlockInputTextarea
            name={name}
            aria-label={ariaLabel}
            nodeId={nodeId}
            value={value}
            disabled={disabled}
            placeholder={
              templateMode ? "{{ earlier_step_output.folder }}" : placeholder
            }
            onChange={onChange}
            onFocus={() => setIsOpen(true)}
            onBlur={() => setTemplateMode(false)}
            // A saved template still needs its remove and edit actions.
            hideActions={!allowTemplate && !hasTemplate}
            className="nopan text-xs"
          />
        </div>
      </PopoverAnchor>
      <PopoverContent
        align="start"
        sideOffset={4}
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onInteractOutside={(event) => {
          if (anchorRef.current?.contains(event.target as Node)) {
            event.preventDefault();
          }
        }}
        className="nopan w-[var(--radix-popover-trigger-width)] overflow-hidden rounded-md border border-border bg-slate-elevation1 p-0 shadow-lg"
      >
        <GmailLabelList
          credentialId={credentialId}
          filter={value}
          isHidden={isHidden}
          onPick={(picked) => {
            onChange(picked);
            setIsOpen(false);
          }}
        />
        {allowTemplate ? (
          <TemplateExpressionRow
            onClick={() => {
              // Focusing the field opens the list, so close it after.
              anchorRef.current?.querySelector("textarea")?.focus();
              setIsOpen(false);
              setTemplateMode(true);
            }}
          />
        ) : null}
      </PopoverContent>
    </Popover>
  );
}

function errorStatus(error: unknown): number | undefined {
  return (error as { response?: { status?: number } } | null)?.response?.status;
}

function isMissingScope(error: unknown): boolean {
  const detail = (
    error as {
      response?: { data?: { detail?: { missing_scope?: boolean } } };
    } | null
  )?.response?.data?.detail;
  return detail?.missing_scope === true;
}

function GmailLabelList({
  credentialId,
  filter,
  isHidden,
  onPick,
}: {
  credentialId: string;
  filter: string;
  isHidden?: (choice: GmailLabelChoice) => boolean;
  onPick: (value: string) => void;
}) {
  const accountFromEarlierStep = isTemplateExpression(credentialId);
  const query = useGmailLabels({
    credentialId,
    enabled: !accountFromEarlierStep,
  });

  if (!credentialId) {
    return (
      <Note>Choose the Gmail account to see its labels, or type a label.</Note>
    );
  }
  if (accountFromEarlierStep) {
    return (
      <Note>
        The account comes from an earlier step, so its labels cannot be listed
        here. Type the label.
      </Note>
    );
  }
  if (isReconnectRequired(query.error)) {
    return (
      <Note>
        <p className="mb-2">
          {isMissingScope(query.error)
            ? "This Gmail account does not let Skyvern read email. Reconnect it and allow reading to see its labels, or type a label."
            : "Reconnect this Gmail account to see its labels, or type a label."}
        </p>
        <a
          href="/integrations"
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-1 text-tertiary-foreground underline hover:text-foreground"
        >
          Open integrations <ExternalLinkIcon className="size-3" />
        </a>
      </Note>
    );
  }
  if (query.isError) {
    return (
      <Note>
        {errorStatus(query.error) === 404
          ? "This Gmail account is not available to you. It may be another member's personal account. Type the label."
          : "The labels could not be loaded. Type the label."}
      </Note>
    );
  }
  if (!query.data) {
    return (
      <div className="space-y-1 px-3 py-2">
        {Array.from({ length: 3 }).map((_, index) => (
          <Skeleton key={index} className="h-4 w-2/3" />
        ))}
      </div>
    );
  }

  const choices = query.data.filter((choice) => !isHidden?.(choice));
  const needle = filter.trim().toLowerCase();
  // A finished choice is not a search, so the field opens on the whole list.
  const settled = choices.some(({ value }) => value.toLowerCase() === needle);
  const shown = settled
    ? choices
    : choices.filter(({ name }) => name.toLowerCase().includes(needle));

  return (
    <div className="max-h-[240px] overflow-y-auto">
      {shown.length === 0 ? (
        <Note>
          No label here has this name. Check the spelling, or keep what you
          typed.
        </Note>
      ) : (
        shown.map((choice) => (
          <button
            key={choice.value}
            type="button"
            onClick={() => onPick(choice.value)}
            className="flex w-full break-words px-3 py-2 text-left text-xs text-foreground hover:bg-muted dark:text-slate-200 dark:hover:bg-slate-700"
          >
            {choice.name}
          </button>
        ))
      )}
    </div>
  );
}

function Note({ children }: { children: React.ReactNode }) {
  return (
    <div className="px-3 py-3 text-xs text-muted-foreground">{children}</div>
  );
}

export { GmailLabelCombobox };
