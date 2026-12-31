import { PickerIdentity } from "@/components/google-account/AccountIdentity";
import type { GoogleOAuthCredential } from "@/api/types";
import type { KeyboardEvent } from "react";
import { CheckIcon, Link2Icon } from "@radix-ui/react-icons";

import { cn } from "@/util/utils";
import type { ConnectedAccountChoice } from "../emberTypes";
import {
  AttentionMarker,
  AttentionTray,
  type AttentionTrayPresentation,
} from "./AttentionTray";
import { keyedChoiceFor, MAX_KEYED_CHOICES } from "./keyedChoice";
import { connectedAccountChoiceLabel } from "./connectedAccountChoiceLabel";

type ConnectedAccountChoiceCardProps = {
  choices: ConnectedAccountChoice[];
  googleAccounts?: GoogleOAuthCredential[];
  selectedConnectionId: string | null;
  disabled: boolean;
  onSelect: (connectionId: string) => void;
  // The provider or integration the accounts belong to, as in "Choose an Outlook account". Unset for a list that
  // can mix providers.
  accountKind?: string;
  // Set when the chat docks this picker above the composer instead of in the transcript.
  tray?: AttentionTrayPresentation;
  // Set inside a question tray, where a pick stays editable until the answer is sent.
  toggleSelection?: boolean;
};

function withArticle(word: string): string {
  return `${/^[aeiou]/i.test(word) ? "an" : "a"} ${word}`;
}

export function ConnectedAccountChoiceCard({
  choices,
  googleAccounts,
  selectedConnectionId,
  disabled,
  onSelect,
  accountKind,
  tray,
  toggleSelection = false,
}: ConnectedAccountChoiceCardProps) {
  const chooseTitle = accountKind
    ? `Choose ${withArticle(accountKind)} account`
    : "Choose an account";
  const groupLabel = accountKind
    ? `Connected ${accountKind} accounts`
    : "Connected accounts";
  // Only active rows send a choice; an inactive one is a link to reconnect it.
  const keyed = tray
    ? choices
        .filter((choice) => choice.state === "active")
        .slice(0, MAX_KEYED_CHOICES)
    : [];
  const rows = (
    <div className="p-1">
      {choices.map((choice) => {
        const selected = selectedConnectionId === choice.connection_id;
        const keyIndex = keyed.indexOf(choice);
        const content = (
          <>
            {keyIndex >= 0 ? (
              <kbd
                aria-hidden
                className="h-4 min-w-4 shrink-0 rounded border border-border px-1 text-center font-mono text-[10px] leading-[14px] text-muted-foreground"
              >
                {keyIndex + 1}
              </kbd>
            ) : (
              <Link2Icon className="size-4 flex-none text-muted-foreground" />
            )}
            <PickerIdentity
              account={{
                credential_name: choice.name,
                email_address: connectedAccountChoiceLabel(choice, choices),
              }}
              google={googleAccounts?.find(
                (item) => item.id === choice.connection_id,
              )}
            />
            <span className="flex flex-none items-center gap-1.5 text-[11px] capitalize text-muted-foreground">
              <span
                className={`size-1.5 rounded-full ${choice.state === "active" ? "bg-success" : "bg-warning"}`}
                aria-hidden="true"
              />
              {choice.state === "active" ? "active" : "Reconnect"}
            </span>
            {selected ? (
              <span className="flex-none text-success">
                <CheckIcon className="size-4" aria-hidden="true" />
                <span className="sr-only">Selected</span>
              </span>
            ) : null}
          </>
        );
        if (choice.state !== "active") {
          return (
            <a
              key={choice.connection_id}
              href="/integrations"
              target="_blank"
              rel="noreferrer"
              className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left outline-none transition-colors hover:bg-accent focus-visible:bg-accent focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
            >
              {content}
            </a>
          );
        }
        return (
          <button
            key={choice.connection_id}
            type="button"
            disabled={disabled || (selected && !toggleSelection)}
            aria-pressed={selected}
            onClick={() => onSelect(choice.connection_id)}
            className={cn(
              "flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left outline-none transition-colors hover:bg-accent focus-visible:bg-accent focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-default disabled:opacity-60",
              toggleSelection &&
                "border border-transparent aria-pressed:border-success aria-pressed:bg-accent",
            )}
          >
            {content}
          </button>
        );
      })}
    </div>
  );

  if (tray) {
    const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
      if (disabled || selectedConnectionId !== null) return;
      const choice = keyedChoiceFor(event, keyed);
      if (!choice) return;
      event.preventDefault();
      onSelect(choice.connection_id);
    };
    return (
      <AttentionTray
        aria-label={groupLabel}
        onKeyDown={onKeyDown}
        title={chooseTitle}
        collapsedTitle={chooseTitle}
        collapsed={tray.collapsed}
        onCollapsedChange={tray.onCollapsedChange}
        minimizeLabel="Minimize account choice"
        upNext={tray.upNext}
      >
        <div className="min-h-0 overflow-y-auto">{rows}</div>
      </AttentionTray>
    );
  }

  return (
    <div
      className="shrink-0 overflow-hidden rounded-lg border border-border bg-slate-elevation2"
      role="group"
      aria-label={groupLabel}
    >
      <div className="flex items-center gap-2 border-b border-border px-3 py-2">
        <span className="flex size-6 flex-none items-center justify-center rounded-md bg-background">
          <Link2Icon className="size-4 text-muted-foreground" />
        </span>
        <span className="text-xs font-semibold text-foreground">
          {chooseTitle}
        </span>
      </div>
      {rows}
    </div>
  );
}

export function ConnectedAccountChoiceMarker() {
  return (
    <AttentionMarker
      icon={<Link2Icon aria-hidden className="size-3.5 shrink-0" />}
      title="Ember needs an account"
    />
  );
}
