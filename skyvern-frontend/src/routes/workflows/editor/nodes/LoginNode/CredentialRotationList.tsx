import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import type { CredentialApiResponse } from "@/api/types";
import { useCredentialsQuery } from "@/routes/workflows/hooks/useCredentialsQuery";
import {
  isCredentialNotFoundError,
  useCredentialQuery,
} from "@/routes/workflows/hooks/useCredentialQuery";
import { useSkyvernCredentialSourceAvailable } from "@/routes/workflows/hooks/useSkyvernCredentialSourceAvailable";
import { getHostname } from "@/util/getHostname";
import { cn } from "@/util/utils";
import { CheckIcon, ChevronDownIcon, Cross2Icon } from "@radix-ui/react-icons";
import { keepPreviousData } from "@tanstack/react-query";
import { useState } from "react";
import { useDebounce } from "use-debounce";

type CredentialListRowProps = {
  credentialId: string;
  credential: CredentialApiResponse | undefined;
  index: number;
  editable: boolean;
  canRemove: boolean;
  onRemove: () => void;
};

function CredentialListRow({
  credentialId,
  credential,
  index,
  editable,
  canRemove,
  onRemove,
}: CredentialListRowProps) {
  const detailQuery = useCredentialQuery(credentialId, {
    enabled: !credential,
  });
  const resolvedCredential = credential ?? detailQuery.data;
  const label =
    resolvedCredential?.name ??
    (detailQuery.isPending
      ? "Loading credential..."
      : isCredentialNotFoundError(detailQuery.error)
        ? "Credential not found"
        : "Couldn't load credential.");

  return (
    <div className="flex items-center gap-2 rounded-md border border-border/60 bg-slate-elevation1/40 px-2 py-1.5">
      <span className="flex size-5 shrink-0 items-center justify-center rounded bg-muted text-[10px] text-tertiary-foreground">
        {index + 1}
      </span>
      <span className="min-w-0 flex-1 truncate text-xs text-foreground dark:text-slate-200">
        {label}
      </span>
      {resolvedCredential?.browser_profile_id ? (
        <span
          className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground"
          title="Has a saved browser profile - runs with this account keep its logged-in session"
        >
          Profile
        </span>
      ) : null}
      <button
        type="button"
        className="text-muted-foreground transition-colors hover:text-foreground disabled:pointer-events-none disabled:opacity-50 dark:text-slate-500 dark:hover:text-slate-200"
        disabled={!editable || !canRemove}
        onClick={onRemove}
        aria-label={`Remove ${label}`}
      >
        <Cross2Icon className="size-3.5" />
      </button>
    </div>
  );
}

type CredentialRotationListProps = {
  credentialIds: Array<string>;
  editable: boolean;
  /** Receives the next pool, never empty; the host persists it. */
  onChange: (credentialIds: Array<string>) => void;
};

function CredentialRotationList({
  credentialIds,
  editable,
  onChange,
}: CredentialRotationListProps) {
  const [query, setQuery] = useState("");
  const [debouncedQuery] = useDebounce(query, 300);
  const skyvernCredentialSourceAvailable =
    useSkyvernCredentialSourceAvailable();
  const { data: credentials = [], isFetching } = useCredentialsQuery({
    enabled: skyvernCredentialSourceAvailable,
    page_size: 100,
    search: debouncedQuery.trim() || undefined,
    placeholderData: keepPreviousData,
  });

  const toggle = (credentialId: string) => {
    if (!editable) return;
    const next = credentialIds.includes(credentialId)
      ? credentialIds.filter((id) => id !== credentialId)
      : [...credentialIds, credentialId];
    if (next.length > 0) {
      onChange(next);
    }
  };

  return (
    <>
      {/* modal: an outside click must only dismiss the picker — non-modal
          popovers let the same click hit the canvas pane, which deselects
          the block and closes the whole config panel. */}
      <Popover modal>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            className="h-auto min-h-10 w-full justify-between px-3 py-2 text-left text-xs font-normal"
            disabled={!editable}
          >
            <span className="truncate">
              {credentialIds.length > 1
                ? `Rotates across ${credentialIds.length} credentials`
                : "Add credentials to rotate"}
            </span>
            <ChevronDownIcon className="ml-2 size-4 shrink-0 text-muted-foreground" />
          </Button>
        </PopoverTrigger>
        <PopoverContent
          className="w-[min(28rem,calc(100vw-2rem))] p-0"
          align="start"
          // Escape must only dismiss the picker; without this it bubbles to
          // the editor's window listener, which closes the whole block panel.
          onEscapeKeyDown={(event) => event.stopPropagation()}
        >
          <Command shouldFilter={false}>
            <CommandInput
              placeholder="Search credentials..."
              value={query}
              onValueChange={setQuery}
            />
            <CommandList>
              {credentials.length === 0 ? (
                <CommandEmpty>
                  {isFetching
                    ? "Searching credentials..."
                    : "No credentials found."}
                </CommandEmpty>
              ) : null}
              <CommandGroup>
                {credentials.map((credential) => {
                  const isSelected = credentialIds.includes(
                    credential.credential_id,
                  );
                  return (
                    <CommandItem
                      key={credential.credential_id}
                      className="cursor-pointer"
                      onSelect={() => toggle(credential.credential_id)}
                    >
                      <div
                        className={cn(
                          "mr-2 flex size-4 items-center justify-center rounded-sm border border-primary",
                          isSelected
                            ? "bg-primary text-primary-foreground"
                            : "opacity-50 [&_svg]:invisible",
                        )}
                      >
                        <CheckIcon className="size-4" />
                      </div>
                      <div className="flex min-w-0 items-center gap-2">
                        <span className="truncate">{credential.name}</span>
                        {credential.browser_profile_id ? (
                          <span className="rounded bg-green-100 px-1.5 py-0.5 text-[10px] text-green-700 dark:bg-green-900/40 dark:text-green-400">
                            saved-profile
                          </span>
                        ) : null}
                        {credential.tested_url ? (
                          <span className="truncate text-[10px] text-muted-foreground">
                            {getHostname(credential.tested_url)}
                          </span>
                        ) : null}
                      </div>
                    </CommandItem>
                  );
                })}
              </CommandGroup>
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>

      <div className="space-y-1">
        {credentialIds.map((credentialId, index) => (
          <CredentialListRow
            key={credentialId}
            credentialId={credentialId}
            credential={credentials.find(
              (credential) => credential.credential_id === credentialId,
            )}
            index={index}
            editable={editable}
            canRemove={credentialIds.length > 1}
            onRemove={() => toggle(credentialId)}
          />
        ))}
      </div>
    </>
  );
}

export { CredentialListRow, CredentialRotationList };
