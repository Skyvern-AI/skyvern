import {
  Cross2Icon,
  ExternalLinkIcon,
  FileIcon,
  PlusIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type ReactNode,
} from "react";
import {
  useQueries,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";
import { useDebounce } from "use-debounce";
import {
  DrivePicker,
  DrivePickerDocsView,
} from "@googleworkspace/drive-picker-react";
import { isAxiosError } from "axios";
import type { GoogleOAuthCredential } from "@/api/types";
import { FolderIcon } from "@/components/icons/FolderIcon";
import { GoogleDriveIcon } from "@/components/icons/GoogleDriveIcon";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverAnchor,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { Skeleton } from "@/components/ui/skeleton";
import { WorkflowBlockInputTextarea } from "@/components/WorkflowBlockInputTextarea";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import {
  googleDriveItemQuery,
  useGoogleDriveFiles,
  useGoogleDriveItem,
  type GoogleDriveItem,
} from "@/hooks/useGoogleDriveFiles";
import {
  getGoogleOAuthCredentialScopesGranted,
  hasGoogleOAuthCredentialScopes,
  useGoogleOAuthCredentials,
} from "@/hooks/useGoogleOAuthCredentials";
import {
  GOOGLE_DRIVE_FILE_SCOPE,
  GOOGLE_DRIVE_REQUIRED_SCOPES,
} from "@/util/googleScopes";
import { isReconnectRequired } from "@/util/googleSheetsErrors";
import { isTemplateExpression } from "@/util/googleSheetsUrl";
import {
  driveIdFromValue,
  driveItemReference,
  drivePickerConfig,
  drivePickerConfigured,
  drivePickerUnavailableReason,
  fetchDrivePickerToken,
} from "@/util/googleDrivePicker";
import { cn, handleInfiniteScroll } from "@/util/utils";
import {
  isLockedByOther,
  refuseMutationDuringYamlCommit,
  selectEditorMutationLocked,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";
import { useWorkflowScopeReadOnly } from "@/routes/workflows/editor/WorkflowScopeContext";
import { WorkflowBlockParameterSelect } from "@/routes/workflows/editor/nodes/WorkflowBlockParameterSelect";
import { TemplateExpressionRow } from "./TemplateExpressionRow";

function isDriveItemNotFound(error: unknown): boolean {
  return (
    isAxiosError<{ detail?: { code?: string } | string }>(error) &&
    error.response?.status === 404 &&
    !(
      typeof error.response.data.detail === "object" &&
      error.response.data.detail.code === "credential_not_accessible"
    )
  );
}

const FOLDER_MIME = "application/vnd.google-apps.folder";

type Kind = "file" | "folder" | "any";

type PickedEvent = { detail: { docs?: Array<{ id?: string }> } };

type Props = {
  nodeId: string;
  name: string;
  credentialId: string;
  kind: Kind;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  className?: string;
  disabled?: boolean;
  "aria-invalid"?: boolean;
  "aria-describedby"?: string;
};

type ListProps = Omit<Props, "kind" | "value" | "onChange"> & {
  value: string[];
  onChange: (value: string[]) => void;
};

// Each name in a Drive list is one Drive API call, so names load in list order with at most this many
// lookups in flight; each settled lookup starts the next.
const DRIVE_NAME_LOOKUP_CONCURRENCY = 4;

function driveItemLookupReference(credentialId: string, value: string) {
  return !credentialId || isTemplateExpression(credentialId)
    ? null
    : driveItemReference(value);
}

// The item route reads with the account's own access, so the chosen item's name needs no picker key.
function useDriveItemForValue(credentialId: string, value: string) {
  return useGoogleDriveItem(
    credentialId || undefined,
    driveItemLookupReference(credentialId, value),
  );
}

function DriveItemNameLine({
  item,
  value,
}: {
  item: GoogleDriveItem | undefined;
  value: string;
}) {
  return (
    <p className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground dark:text-slate-400">
      {!item?.name ? (
        <span className="truncate" title={value}>
          —
        </span>
      ) : (
        <>
          {item.is_folder ? (
            <FolderIcon className="size-3.5 shrink-0" />
          ) : (
            <FileIcon className="size-3.5 shrink-0" />
          )}
          <span className="truncate" title={value}>
            {item.name}
          </span>
        </>
      )}
    </p>
  );
}

// Shows a chosen item by its name; clicking it edits the stored ID as text. The field stays text while it
// is being edited, while `open` (its browse list is showing), before the name loads, and when the lookup fails.
function DriveItemChipField({
  credentialId,
  value,
  open = false,
  disabled,
  className,
  children,
  ...ariaProps
}: {
  credentialId: string;
  value: string;
  open?: boolean;
  disabled?: boolean;
  className?: string;
  children: ReactNode;
  "aria-invalid"?: boolean;
  "aria-describedby"?: string;
}) {
  const [editing, setEditing] = useState(false);
  const fieldRef = useRef<HTMLDivElement>(null);
  const chipRef = useRef<HTMLButtonElement>(null);
  const focusInputOnEdit = useRef(false);
  // A click inside the field (its parameter menu, its browse list) blurs the text first; that blur is not
  // the end of an edit, so it must not swap the text back to the chip under the pointer.
  const pointerDownInside = useRef(false);
  const item = useDriveItemForValue(credentialId, value);
  const notFound = item.isError && isDriveItemNotFound(item.error);
  const chipItem = !editing && !open ? item.data : undefined;

  useEffect(() => {
    if (!editing || !focusInputOnEdit.current) return;
    focusInputOnEdit.current = false;
    fieldRef.current?.querySelector("textarea")?.focus();
  }, [editing]);

  // Picking from the browse list removes the focused row, which fires no blur, so the list closing with
  // focus outside the field also ends the edit.
  const wasOpen = useRef(open);
  useEffect(() => {
    if (
      wasOpen.current &&
      !open &&
      !fieldRef.current?.contains(document.activeElement)
    ) {
      setEditing(false);
    }
    wasOpen.current = open;
  }, [open]);

  const isChipEvent = (event: FocusEvent<HTMLDivElement>) => {
    const target: EventTarget = event.target;
    return target === chipRef.current;
  };

  const handleBlur = (event: FocusEvent<HTMLDivElement>) => {
    if (isChipEvent(event)) return;
    if (pointerDownInside.current) {
      pointerDownInside.current = false;
      return;
    }
    const next = event.relatedTarget;
    if (next instanceof Node && event.currentTarget.contains(next)) return;
    setEditing(false);
  };

  return (
    <div
      ref={fieldRef}
      className="space-y-1"
      onFocus={(event) => {
        if (!isChipEvent(event)) setEditing(true);
      }}
      onBlur={handleBlur}
      onPointerDownCapture={() => {
        pointerDownInside.current = true;
      }}
      onPointerUpCapture={() => {
        pointerDownInside.current = false;
      }}
    >
      {chipItem?.name ? (
        <button
          ref={chipRef}
          type="button"
          disabled={disabled}
          title={value}
          onClick={() => {
            focusInputOnEdit.current = true;
            setEditing(true);
          }}
          {...ariaProps}
          className={cn(
            "nopan flex min-h-9 w-full items-center gap-2 rounded-md border border-input bg-transparent px-3 py-1 text-left text-xs hover:bg-muted disabled:cursor-not-allowed disabled:opacity-60 disabled:hover:bg-transparent dark:hover:bg-slate-700",
            ariaProps["aria-invalid"] && "border-destructive",
            className,
          )}
        >
          {chipItem.is_folder ? (
            <FolderIcon className="size-4 shrink-0" />
          ) : (
            <FileIcon className="size-4 shrink-0" />
          )}
          <span className="min-w-0 flex-1 truncate">{chipItem.name}</span>
        </button>
      ) : (
        children
      )}
      {notFound ? (
        <p className="text-xs text-muted-foreground dark:text-slate-400">
          Not found in this account
        </p>
      ) : null}
    </div>
  );
}

function useBoundedDriveItems(
  credentialId: string,
  values: string[],
): UseQueryResult<GoogleDriveItem>[] {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const opened = new Set<string>();
  // Settled lookups stay enabled (their names come from the cache); unsettled ones open in list order.
  const queries = values.map((value) => {
    const reference = driveItemLookupReference(credentialId, value);
    const query = googleDriveItemQuery(
      credentialGetter,
      credentialId,
      reference,
    );
    if (!reference) return query;
    const status = queryClient.getQueryState(query.queryKey)?.status;
    if (status === "success" || status === "error" || opened.has(reference)) {
      return query;
    }
    if (opened.size < DRIVE_NAME_LOOKUP_CONCURRENCY) {
      opened.add(reference);
      return query;
    }
    return googleDriveItemQuery(credentialGetter, credentialId, null);
  });
  // A failed lookup leaves data unchanged, so status changes also re-render to open the next lookup.
  // Names are display-only (the saved value is the ID), so no automatic refetch or retry of a cached
  // failure on remount can burst past the limit.
  return useQueries({
    queries: queries.map((query) => ({
      ...query,
      notifyOnChangeProps: ["data", "status"] as const,
      staleTime: Infinity,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      retryOnMount: false,
    })),
  });
}

function DriveItemNameList({
  credentialId,
  values,
}: {
  credentialId: string;
  values: string[];
}) {
  const results = useBoundedDriveItems(credentialId, values);
  // One row per line, in order, so a line without a name keeps its row and later names stay beside their IDs.
  if (!results.some((result) => result.data?.name)) return null;
  return (
    <>
      {results.map((result, index) => (
        <DriveItemNameLine
          key={`${values[index]}:${index}`}
          item={result.data}
          value={values[index] ?? ""}
        />
      ))}
    </>
  );
}

function DriveFileCombobox({
  nodeId,
  name,
  credentialId,
  kind,
  value,
  onChange,
  placeholder,
  className,
  disabled,
  ...ariaProps
}: Props) {
  const [isOpen, setIsOpen] = useState(false);
  const [templateMode, setTemplateMode] = useState(false);
  const [picker, setPicker] = useState<{
    token: string;
    fileIds?: string;
  } | null>(null);
  const [pickerError, setPickerError] = useState<string | null>(null);
  const anchorRef = useRef<HTMLDivElement>(null);
  const queryClient = useQueryClient();
  const mutationLocked = useWorkflowYamlEditorStore(selectEditorMutationLocked);
  const { credentials } = useGoogleOAuthCredentials();

  const account = credentials.find((c) => c.id === credentialId);
  const wholeDrive = account
    ? hasGoogleOAuthCredentialScopes(account, GOOGLE_DRIVE_REQUIRED_SCOPES)
    : null;
  const effectiveTemplateMode =
    templateMode ||
    isTemplateExpression(value) ||
    isTemplateExpression(credentialId);
  const canPick = Boolean(credentialId) && !disabled && !effectiveTemplateMode;
  const pastedId = effectiveTemplateMode ? null : driveIdFromValue(value);

  const [debouncedQuery] = useDebounce(pastedId ? "" : value.trim(), 300);
  const searchQuery = isTemplateExpression(debouncedQuery)
    ? ""
    : debouncedQuery;

  // Only accounts limited to chosen files need to know whether a pasted link is already granted.
  const grantedCheckEnabled =
    canPick && wholeDrive === false && Boolean(pastedId);
  const grantedListing = useGoogleDriveFiles({
    credentialId,
    folders: kind === "folder",
    query: "",
    enabled: grantedCheckEnabled,
  });
  const pastedIdGranted =
    grantedListing.data?.pages.some((p) =>
      p.files.some((f) => f.id === pastedId),
    ) ?? false;
  const {
    hasNextPage: grantedHasNextPage,
    isFetchingNextPage: grantedFetchingNextPage,
    isFetchNextPageError: grantedNextPageFailed,
    fetchNextPage: fetchNextGrantedPage,
  } = grantedListing;
  useEffect(() => {
    if (
      !grantedCheckEnabled ||
      pastedIdGranted ||
      !grantedHasNextPage ||
      grantedFetchingNextPage ||
      grantedNextPageFailed
    ) {
      return;
    }
    void fetchNextGrantedPage();
  }, [
    grantedCheckEnabled,
    pastedIdGranted,
    grantedHasNextPage,
    grantedFetchingNextPage,
    grantedNextPageFailed,
    fetchNextGrantedPage,
  ]);
  const showGiveAccess =
    grantedCheckEnabled &&
    grantedListing.isSuccess &&
    !grantedHasNextPage &&
    !pastedIdGranted;
  const grantedCheckFailed =
    grantedCheckEnabled &&
    grantedNextPageFailed &&
    !grantedFetchingNextPage &&
    !pastedIdGranted;

  const openPicker = (fileId?: string) => {
    if (disabled || mutationLocked) return;
    setIsOpen(false);
    setPickerError(null);
    fetchDrivePickerToken(credentialId)
      .then((token) => setPicker({ token, fileIds: fileId }))
      .catch((error: unknown) =>
        setPickerError(pickerTokenErrorMessage(error)),
      );
  };

  const handlePicked = (event: PickedEvent) => {
    const id = event.detail.docs?.[0]?.id;
    setPicker(null);
    if (!id || refuseMutationDuringYamlCommit()) return;
    onChange(id);
    void queryClient.invalidateQueries({ queryKey: ["googleDrive", "files"] });
    // A pasted ID can have a cached 404 from before the picker granted access to it.
    void queryClient.invalidateQueries({
      queryKey: ["googleDrive", "item", credentialId, id],
      exact: true,
    });
  };

  return (
    <div className="space-y-1">
      <DriveItemChipField
        credentialId={credentialId}
        value={pastedId ? value : ""}
        open={isOpen && canPick}
        disabled={disabled}
        className={className}
        {...ariaProps}
      >
        <Popover open={isOpen && canPick} onOpenChange={setIsOpen}>
          <PopoverAnchor asChild>
            <div ref={anchorRef} className="relative">
              <WorkflowBlockInputTextarea
                name={name}
                nodeId={nodeId}
                value={value}
                onChange={(next) => {
                  if (templateMode && !next) setTemplateMode(false);
                  onChange(next);
                }}
                onFocus={() => canPick && setIsOpen(true)}
                disabled={disabled}
                placeholder={
                  effectiveTemplateMode
                    ? kind === "folder"
                      ? "{{ target_folder_url }}"
                      : "{{ source_file_url }}"
                    : placeholder
                }
                className={cn("nopan text-xs", className)}
                {...ariaProps}
              />
            </div>
          </PopoverAnchor>
          <PopoverContent
            align="start"
            sideOffset={4}
            onOpenAutoFocus={(e) => e.preventDefault()}
            onInteractOutside={(e) => {
              if (anchorRef.current?.contains(e.target as Node)) {
                e.preventDefault();
              }
            }}
            className="nopan w-[var(--radix-popover-trigger-width)] overflow-hidden rounded-md border border-border bg-slate-elevation1 p-0 shadow-lg"
          >
            <DriveListPanel
              credentialId={credentialId}
              kind={kind}
              query={searchQuery}
              onPick={(id) => {
                onChange(id);
                setIsOpen(false);
              }}
            />
            <TemplateExpressionRow
              onClick={() => {
                setIsOpen(false);
                setTemplateMode(true);
              }}
            />
          </PopoverContent>
        </Popover>
      </DriveItemChipField>

      {showGiveAccess ? (
        <p className="text-xs text-muted-foreground dark:text-slate-400">
          This account opens only files chosen for it.{" "}
          <button
            type="button"
            disabled={drivePickerUnavailableReason !== null || mutationLocked}
            onClick={() => openPicker(pastedId ?? undefined)}
            className="font-medium text-foreground underline disabled:cursor-not-allowed disabled:no-underline disabled:opacity-60 dark:text-slate-200"
          >
            Give access in Drive
          </button>
          {drivePickerUnavailableReason ? (
            <> ({drivePickerUnavailableReason})</>
          ) : null}
        </p>
      ) : grantedCheckFailed ? (
        <p className="text-xs text-amber-700 dark:text-amber-200">
          Couldn't check whether this account can open this file.{" "}
          <button
            type="button"
            onClick={() => void fetchNextGrantedPage()}
            className="font-medium underline"
          >
            Retry
          </button>
        </p>
      ) : null}

      {pickerError ? (
        <p className="text-xs text-amber-700 dark:text-amber-200">
          {pickerError}
        </p>
      ) : null}

      {picker ? (
        <DrivePicker
          client-id={drivePickerConfig.clientId}
          app-id={drivePickerConfig.appId}
          developer-key={drivePickerConfig.apiKey}
          oauth-token={picker.token}
          onPicked={(e) => handlePicked(e as unknown as PickedEvent)}
          onCanceled={() => setPicker(null)}
        >
          <DrivePickerDocsView
            enable-drives={picker.fileIds ? undefined : "true"}
            include-folders="true"
            select-folder-enabled={kind === "file" ? "false" : "true"}
            mime-types={kind === "folder" ? FOLDER_MIME : undefined}
            file-ids={picker.fileIds}
          />
        </DrivePicker>
      ) : null}
    </div>
  );
}

type ListPanelProps = {
  credentialId: string;
  kind: Kind;
  query: string;
  onPick: (id: string) => void;
};

function DriveListPanel({ credentialId, kind, query, onPick }: ListPanelProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const listing = useGoogleDriveFiles({
    credentialId,
    folders: kind === "folder",
    query,
    enabled: true,
  });
  const items = useMemo(
    () => listing.data?.pages.flatMap((p) => p.files) ?? [],
    [listing.data],
  );
  const searchIncomplete =
    listing.data?.pages.some((p) => p.incomplete_search) ?? false;
  const {
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
  } = listing;

  // A short page leaves nothing to scroll, so keep fetching until the panel scrolls or the list ends.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !hasNextPage || isFetchingNextPage || isFetchNextPageError) {
      return;
    }
    if (el.scrollHeight <= el.clientHeight) {
      void fetchNextPage();
    }
  }, [
    items.length,
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
  ]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const handler = (e: WheelEvent) => e.stopPropagation();
    el.addEventListener("wheel", handler, { passive: true });
    return () => el.removeEventListener("wheel", handler);
  }, []);

  const noun = kind === "folder" ? "folders" : "files";

  if (isReconnectRequired(listing.error)) {
    return (
      <div className="w-full p-3 text-xs">
        <p className="mb-2 text-foreground dark:text-slate-200">
          Reconnect this Google account to list its Drive {noun}.
        </p>
        <a
          href="/integrations"
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-1 text-tertiary-foreground underline hover:text-foreground"
        >
          Open integrations <ExternalLinkIcon className="size-3" />
        </a>
      </div>
    );
  }

  return (
    <>
      <div
        ref={scrollRef}
        className="max-h-[280px] overflow-y-auto"
        onScroll={(e) =>
          handleInfiniteScroll(
            e,
            fetchNextPage,
            (hasNextPage ?? false) && !isFetchNextPageError,
            isFetchingNextPage,
          )
        }
      >
        {listing.isLoading ? (
          <div className="space-y-1 px-3 py-2">
            {Array.from({ length: 4 }).map((_, i) => (
              <div key={i} className="space-y-1">
                <Skeleton className="h-3.5 w-3/4" />
                <Skeleton className="h-3 w-1/2" />
              </div>
            ))}
          </div>
        ) : listing.error && !isFetchNextPageError ? (
          <div className="px-3 py-3 text-xs text-amber-700 dark:text-amber-200">
            Could not load {noun}. Please try again.
          </div>
        ) : (
          <>
            {items.length === 0 && !hasNextPage && !isFetchNextPageError ? (
              <div className="px-3 py-3 text-xs text-muted-foreground dark:text-slate-500">
                {query
                  ? `No ${noun} match "${query}".`
                  : `No ${noun} this account can open yet.`}
              </div>
            ) : null}
            {items.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => onPick(item.id)}
                className="flex w-full flex-col gap-0.5 px-3 py-2 text-left text-xs hover:bg-muted dark:hover:bg-slate-700"
              >
                <span className="font-medium text-foreground dark:text-slate-200">
                  {item.name}
                </span>
                {item.modified_time ? (
                  <span className="text-muted-foreground dark:text-slate-500">
                    Modified {new Date(item.modified_time).toLocaleString()}
                  </span>
                ) : null}
              </button>
            ))}
            {isFetchNextPageError && !isFetchingNextPage ? (
              <button
                type="button"
                onClick={() => void fetchNextPage()}
                className="w-full px-3 py-2 text-left text-xs text-amber-700 hover:bg-muted dark:text-amber-200 dark:hover:bg-slate-700"
              >
                Could not load more {noun}. Retry
              </button>
            ) : null}
            {isFetchingNextPage ? (
              <div className="flex items-center justify-center py-2">
                <ReloadIcon className="size-3 animate-spin text-muted-foreground" />
              </div>
            ) : null}
          </>
        )}
      </div>
      {searchIncomplete ? (
        <div className="border-t px-3 py-2 text-xs text-muted-foreground dark:text-slate-500">
          Some shared drives could not be searched. If a{" "}
          {kind === "folder" ? "folder" : "file"} is missing, paste its link.
        </div>
      ) : null}
    </>
  );
}

// Only the account's owner gets a picker token, narrowed to chosen files when the grant holds drive.file.
function canOpenDrivePicker(account: GoogleOAuthCredential | undefined) {
  return Boolean(
    account?.connected_by_you &&
    getGoogleOAuthCredentialScopesGranted(account).includes(
      GOOGLE_DRIVE_FILE_SCOPE,
    ),
  );
}

const PICKER_TOKEN_FALLBACK_MESSAGE = "Couldn't open Google Drive. Try again.";

// The three 403 refusals arrive as plain Errors; any other failure (a 409 asking to reconnect or retry, a 5xx)
// is an axios error whose structured detail may carry a message.
function pickerTokenErrorMessage(error: unknown): string {
  if (!isAxiosError<{ detail?: unknown }>(error)) {
    return error instanceof Error && error.message
      ? error.message
      : PICKER_TOKEN_FALLBACK_MESSAGE;
  }
  const detail = error.response?.data?.detail;
  return detail &&
    typeof detail === "object" &&
    "message" in detail &&
    typeof detail.message === "string" &&
    detail.message
    ? detail.message
    : PICKER_TOKEN_FALLBACK_MESSAGE;
}

function DriveFileInput(props: Props) {
  const { credentials } = useGoogleOAuthCredentials();
  const account = credentials.find((c) => c.id === props.credentialId);
  const scopeReadOnly = useWorkflowScopeReadOnly();
  const mutationLocked = useWorkflowYamlEditorStore(selectEditorMutationLocked);
  const locked = Boolean(props.disabled) || scopeReadOnly;
  const pickerAvailable =
    drivePickerConfigured &&
    canOpenDrivePicker(account) &&
    Boolean(props.credentialId);
  const [picker, setPicker] = useState<{
    credentialId: string;
    token: string;
  } | null>(null);
  const [pickerError, setPickerError] = useState<{
    credentialId: string;
    message: string;
  } | null>(null);
  // Once its text input has had focus, an emptied field turns back into the picker button only when its value
  // changes with focus outside the field: a blur alone (another window, the Drive button) keeps the input.
  const [textActive, setTextActive] = useState(false);
  const fieldRef = useRef<HTMLDivElement>(null);
  const focusTextOnReveal = useRef(false);
  const queryClient = useQueryClient();
  const pickerMessage =
    pickerError?.credentialId === props.credentialId
      ? pickerError.message
      : null;
  const showEmptyCta =
    pickerAvailable && !props.value.trim() && !textActive && !pickerMessage;

  useEffect(() => {
    if (!fieldRef.current?.contains(document.activeElement)) {
      setTextActive(false);
    }
  }, [props.value]);

  useEffect(() => {
    if (!textActive || !focusTextOnReveal.current) return;
    focusTextOnReveal.current = false;
    fieldRef.current?.querySelector("textarea")?.focus();
  }, [textActive]);

  // The server lists Drive with the account's own token, so every account can browse without the picker.
  const textInput =
    props.kind !== "any" ? (
      <DriveFileCombobox {...props} />
    ) : (
      <DriveItemChipField
        credentialId={props.credentialId}
        value={props.value}
        disabled={props.disabled}
        className={props.className}
        aria-invalid={props["aria-invalid"]}
        aria-describedby={props["aria-describedby"]}
      >
        <WorkflowBlockInputTextarea
          name={props.name}
          nodeId={props.nodeId}
          value={props.value}
          onChange={props.onChange}
          placeholder={props.placeholder}
          disabled={props.disabled}
          aria-invalid={props["aria-invalid"]}
          aria-describedby={props["aria-describedby"]}
          className={cn("nopan text-xs", props.className)}
        />
      </DriveItemChipField>
    );

  const openPicker = () => {
    if (locked || mutationLocked) return;
    const credentialId = props.credentialId;
    setPickerError(null);
    fetchDrivePickerToken(credentialId)
      .then((token) => setPicker({ credentialId, token }))
      .catch((error: unknown) =>
        setPickerError({
          credentialId,
          message: pickerTokenErrorMessage(error),
        }),
      );
  };

  const handlePicked = (event: PickedEvent) => {
    const id = event.detail.docs?.[0]?.id;
    setPicker(null);
    if (!id || refuseMutationDuringYamlCommit()) return;
    props.onChange(id);
    void queryClient.invalidateQueries({ queryKey: ["googleDrive", "files"] });
    // A pasted ID can have a cached 404 from before the picker granted access to it.
    void queryClient.invalidateQueries({
      queryKey: ["googleDrive", "item", props.credentialId, id],
      exact: true,
    });
  };

  const itemNoun =
    props.kind === "folder"
      ? "folder"
      : props.kind === "file"
        ? "file"
        : "file or folder";
  const emptyCta = (
    <div
      className={cn(
        "nopan flex min-h-9 w-full items-center gap-2 rounded-md border border-input bg-transparent pl-2 pr-1",
        props["aria-invalid"] && "border-destructive",
        props.className,
      )}
    >
      <button
        type="button"
        disabled={locked || mutationLocked}
        onClick={openPicker}
        aria-invalid={props["aria-invalid"]}
        aria-describedby={props["aria-describedby"]}
        className="flex min-w-0 flex-1 items-center gap-2 py-1.5 text-left text-xs text-muted-foreground hover:text-foreground disabled:cursor-not-allowed disabled:opacity-60 disabled:hover:text-muted-foreground"
      >
        <GoogleDriveIcon className="size-4 shrink-0" />
        <span className="truncate">Choose a {itemNoun} in Google Drive</span>
      </button>
      {locked || mutationLocked ? null : (
        <button
          type="button"
          onClick={() => {
            focusTextOnReveal.current = true;
            setTextActive(true);
          }}
          className="shrink-0 px-1 text-xs text-foreground underline underline-offset-2 hover:opacity-80"
        >
          Paste a link
        </button>
      )}
      {locked || mutationLocked ? null : (
        <Popover>
          <PopoverTrigger asChild>
            <button
              type="button"
              aria-label="Use a value from an earlier step"
              className="shrink-0 rounded p-1 hover:bg-muted"
            >
              <PlusIcon className="size-4" />
            </button>
          </PopoverTrigger>
          <PopoverContent className="w-fit max-w-sm">
            <WorkflowBlockParameterSelect
              nodeId={props.nodeId}
              onAdd={(key) => {
                if (!isLockedByOther()) props.onChange(`{{${key}}}`);
              }}
            />
          </PopoverContent>
        </Popover>
      )}
    </div>
  );

  return (
    <div className="space-y-1">
      <div ref={fieldRef} className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          {showEmptyCta ? (
            emptyCta
          ) : (
            <div onFocus={() => setTextActive(true)}>{textInput}</div>
          )}
        </div>
        {pickerAvailable && !showEmptyCta ? (
          <TooltipProvider>
            <Tooltip delayDuration={300}>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  disabled={locked || mutationLocked}
                  onClick={openPicker}
                  aria-label="Choose from Google Drive"
                  className="nopan size-9 shrink-0 border border-input"
                >
                  <GoogleDriveIcon className="size-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>Choose from Google Drive</TooltipContent>
            </Tooltip>
          </TooltipProvider>
        ) : null}
      </div>
      {pickerMessage ? (
        <p className="text-xs text-muted-foreground dark:text-slate-400">
          {pickerMessage}
        </p>
      ) : null}
      {picker?.credentialId === props.credentialId ? (
        <DrivePicker
          client-id={drivePickerConfig.clientId}
          app-id={drivePickerConfig.appId}
          developer-key={drivePickerConfig.apiKey}
          oauth-token={picker.token}
          onPicked={(event) => handlePicked(event as unknown as PickedEvent)}
          onCanceled={() => setPicker(null)}
        >
          <DrivePickerDocsView
            include-folders="true"
            select-folder-enabled={props.kind === "file" ? "false" : "true"}
            mime-types={props.kind === "folder" ? FOLDER_MIME : undefined}
          />
          <DrivePickerDocsView
            enable-drives="true"
            include-folders="true"
            select-folder-enabled={props.kind === "file" ? "false" : "true"}
            mime-types={props.kind === "folder" ? FOLDER_MIME : undefined}
          />
        </DrivePicker>
      ) : null}
    </div>
  );
}

function DriveFileListItem({
  item,
  value,
  disabled,
  onRemove,
}: {
  item: UseQueryResult<GoogleDriveItem>;
  value: string;
  disabled?: boolean;
  onRemove: () => void;
}) {
  const label = item.data?.name ?? value;
  const isFolder = item.data?.is_folder ?? value.includes("/folders/");
  const notFound = item.isError && isDriveItemNotFound(item.error);

  return (
    <div className="rounded-md border border-input bg-transparent px-2 py-1.5 text-xs">
      <div className="flex min-w-0 items-center gap-2">
        {isFolder ? (
          <FolderIcon className="size-4 shrink-0" />
        ) : (
          <FileIcon className="size-4 shrink-0" />
        )}
        <span className="min-w-0 flex-1 truncate" title={value}>
          {label}
        </span>
        <button
          type="button"
          disabled={disabled}
          onClick={onRemove}
          aria-label={`Remove ${label}`}
          className="shrink-0 text-muted-foreground hover:text-foreground disabled:cursor-not-allowed disabled:opacity-60"
        >
          <Cross2Icon className="size-3.5" />
        </button>
      </div>
      {notFound ? (
        <p className="mt-1 text-muted-foreground dark:text-slate-400">
          Not found in this account
        </p>
      ) : null}
    </div>
  );
}

function DriveFileListRows({
  credentialId,
  values,
  disabled,
  onRemove,
}: {
  credentialId: string;
  values: string[];
  disabled?: boolean;
  onRemove: (index: number) => void;
}) {
  const results = useBoundedDriveItems(credentialId, values);
  return (
    <div className="space-y-1">
      {results.map((result, index) => (
        <DriveFileListItem
          key={`${values[index]}:${index}`}
          item={result}
          value={values[index] ?? ""}
          disabled={disabled}
          onRemove={() => onRemove(index)}
        />
      ))}
    </div>
  );
}

function DriveFileListInput(props: ListProps) {
  const { credentials } = useGoogleOAuthCredentials();
  const account = credentials.find((c) => c.id === props.credentialId);
  const canOpenPicker = canOpenDrivePicker(account);
  const [textMode, setTextMode] = useState(false);
  const [picker, setPicker] = useState<{
    credentialId: string;
    token: string;
  } | null>(null);
  const [pickerError, setPickerError] = useState<{
    credentialId: string;
    message: string;
  } | null>(null);
  const queryClient = useQueryClient();
  const scopeReadOnly = useWorkflowScopeReadOnly();
  const mutationLocked = useWorkflowYamlEditorStore(selectEditorMutationLocked);
  const locked = Boolean(props.disabled) || scopeReadOnly;
  const pickerMessage =
    pickerError?.credentialId === props.credentialId
      ? pickerError.message
      : null;
  const textInput = (
    <div className="space-y-1">
      <WorkflowBlockInputTextarea
        name={props.name}
        nodeId={props.nodeId}
        value={props.value.join("\n")}
        onChange={(text) =>
          props.onChange(
            text
              .split(/\r?\n/)
              .map((value) => value.trim())
              .filter(Boolean),
          )
        }
        placeholder={props.placeholder}
        disabled={props.disabled}
        aria-invalid={props["aria-invalid"]}
        aria-describedby={props["aria-describedby"]}
        className={cn("nopan text-xs", props.className)}
      />
      <DriveItemNameList
        credentialId={props.credentialId}
        values={props.value}
      />
    </div>
  );

  const openPicker = () => {
    if (locked || mutationLocked) return;
    const credentialId = props.credentialId;
    setPickerError(null);
    fetchDrivePickerToken(credentialId)
      .then((token) => setPicker({ credentialId, token }))
      .catch((error: unknown) =>
        setPickerError({
          credentialId,
          message: pickerTokenErrorMessage(error),
        }),
      );
  };

  const handlePicked = (event: PickedEvent) => {
    const picked = new Set(
      event.detail.docs?.flatMap(({ id }) => (id ? [id] : [])),
    );
    setPicker(null);
    if (picked.size === 0 || locked || refuseMutationDuringYamlCommit()) return;
    // The picker returns bare IDs, so an item already listed as a link is matched by its Drive ID, not added again.
    const listed = new Set(
      props.value.flatMap((value) => [value, driveIdFromValue(value)]),
    );
    const added = [...picked].filter((id) => !listed.has(id));
    if (added.length > 0) props.onChange([...props.value, ...added]);
    for (const id of added) {
      void queryClient.invalidateQueries({
        queryKey: ["googleDrive", "item", props.credentialId, id],
        exact: true,
      });
    }
    // A listed item can have a cached 404 from before the picker granted access; dropping it lets the bounded
    // loader re-request it under its own reference (a link keeps its resource key). A listed name refetches nothing.
    for (const value of props.value) {
      const id = driveIdFromValue(value);
      const reference = driveItemLookupReference(props.credentialId, value);
      if (!id || !reference || !picked.has(id)) continue;
      const queryKey = ["googleDrive", "item", props.credentialId, reference];
      if (queryClient.getQueryState(queryKey)?.status === "error") {
        queryClient.removeQueries({ queryKey, exact: true });
      }
    }
  };

  if (!drivePickerConfigured || !canOpenPicker) {
    return textInput;
  }
  if (pickerMessage) {
    return (
      <div className="space-y-1">
        {textInput}
        <div className="flex items-center gap-2 text-xs text-muted-foreground dark:text-slate-400">
          <span>{pickerMessage}</span>
          <button
            type="button"
            disabled={locked || mutationLocked}
            onClick={openPicker}
            className="shrink-0 font-medium underline disabled:cursor-not-allowed disabled:no-underline disabled:opacity-60"
          >
            Try again
          </button>
        </div>
      </div>
    );
  }

  const pickerElement =
    picker?.credentialId === props.credentialId ? (
      <DrivePicker
        client-id={drivePickerConfig.clientId}
        app-id={drivePickerConfig.appId}
        developer-key={drivePickerConfig.apiKey}
        oauth-token={picker.token}
        multiselect
        onPicked={(event) => handlePicked(event as unknown as PickedEvent)}
        onCanceled={() => setPicker(null)}
      >
        <DrivePickerDocsView
          include-folders="true"
          select-folder-enabled="false"
        />
        <DrivePickerDocsView
          enable-drives="true"
          include-folders="true"
          select-folder-enabled="false"
        />
      </DrivePicker>
    ) : null;

  return (
    <div className="space-y-2">
      {textMode ? (
        textInput
      ) : (
        <DriveFileListRows
          credentialId={props.credentialId}
          values={props.value}
          disabled={locked || mutationLocked}
          onRemove={(index) => {
            if (locked || refuseMutationDuringYamlCommit()) return;
            props.onChange(props.value.filter((_, item) => item !== index));
          }}
        />
      )}
      <Button
        type="button"
        disabled={locked || mutationLocked}
        onClick={openPicker}
        aria-invalid={props["aria-invalid"]}
        aria-describedby={props["aria-describedby"]}
        className={cn("w-full", props.className)}
      >
        Choose from Google Drive
      </Button>
      {!textMode ? (
        <button
          type="button"
          disabled={props.disabled}
          onClick={() => setTextMode(true)}
          className="text-xs text-muted-foreground underline disabled:cursor-not-allowed disabled:no-underline disabled:opacity-60 dark:text-slate-400"
        >
          Paste a link or use an input instead
        </button>
      ) : null}
      {pickerElement}
    </div>
  );
}

export { DriveFileCombobox, DriveFileInput, DriveFileListInput };
