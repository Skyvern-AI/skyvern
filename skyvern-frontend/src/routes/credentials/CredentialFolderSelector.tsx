import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneListMessage,
  PhoneListSkeleton,
} from "@/components/phone/PhoneList";
import { useContext, useState, useMemo } from "react";
import {
  CheckIcon,
  Cross2Icon,
  MagnifyingGlassIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { FolderIcon } from "@/components/icons/FolderIcon";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { Input } from "@/components/ui/input";
import { SelectPortalContainer } from "@/components/ui/select";
import { cn, handleInfiniteScroll } from "@/util/utils";
import { useInfiniteCredentialFoldersQuery } from "./hooks/useInfiniteCredentialFoldersQuery";
import { useUpdateCredentialFolderAssignmentMutation } from "./hooks/useCredentialFolderMutations";
import { useDebounce } from "use-debounce";
import { Skeleton } from "@/components/ui/skeleton";
import type { CredentialFolder } from "./types/credentialFolderTypes";

interface CredentialFolderSelectorProps {
  dialog?: { open: boolean; onOpenChange: (open: boolean) => void };
  credentialId?: string;
  currentFolderId: string | null;
  bulkCount?: number;
  onBulkFolderSelect?: (folderId: string | null) => Promise<void>;
  bulkHasFolders?: boolean;
  disabled?: boolean;
  trigger?: React.ReactNode;
  onFolderSelect?: (folder: CredentialFolder | null) => void;
}

function CredentialFolderSelector({
  dialog,
  credentialId,
  currentFolderId,
  bulkCount,
  onBulkFolderSelect,
  bulkHasFolders = true,
  disabled = false,
  trigger,
  onFolderSelect,
}: CredentialFolderSelectorProps) {
  const isPhone = useIsBelowMd();
  const dialogContainer = useContext(SelectPortalContainer);
  const [localOpen, setLocalOpen] = useState(false);
  const open = dialog?.open ?? localOpen;
  const setOpen = dialog?.onOpenChange ?? setLocalOpen;
  const [search, setSearch] = useState("");
  const [debouncedSearch] = useDebounce(search, 500);
  const isTyping = search !== debouncedSearch;
  const isBulkMode = (bulkCount ?? 0) > 0 && Boolean(onBulkFolderSelect);

  const {
    data,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isFetching,
    isError,
  } = useInfiniteCredentialFoldersQuery({
    search: debouncedSearch,
    page_size: 20,
  });

  const folders = useMemo(() => {
    return data?.pages.flatMap((page) => page) ?? [];
  }, [data]);

  const updateFolderMutation = useUpdateCredentialFolderAssignmentMutation();

  const handleFolderSelect = async (folderId: string | null) => {
    // Close before the request; progress feedback lives in the caller's toast
    // or the bulk bar's Processing label, not in a hanging popover.
    setOpen(false);
    setSearch("");
    if (onFolderSelect) {
      onFolderSelect(
        folderId
          ? (folders.find((folder) => folder.folder_id === folderId) ?? null)
          : null,
      );
      return;
    }
    if (isBulkMode && onBulkFolderSelect) {
      await onBulkFolderSelect(folderId);
      return;
    }
    if (credentialId) {
      try {
        await updateFolderMutation.mutateAsync({
          credentialId,
          data: { folder_id: folderId },
        });
      } catch {
        // onError toast already surfaces the failure
      }
      return;
    }
    if (import.meta.env.DEV) {
      console.warn(
        "CredentialFolderSelector needs credentialId (single mode) or onBulkFolderSelect (bulk mode).",
      );
    }
  };

  const content = (
    <>
      <div className="border-b p-3 max-md:p-0 max-md:pb-3">
        <h4 className="mb-2 text-sm font-medium max-md:hidden">
          {isBulkMode
            ? `Move ${bulkCount} credential${bulkCount === 1 ? "" : "s"} to folder`
            : onFolderSelect
              ? "Choose target folder"
              : "Move to folder"}
        </h4>
        <div className="relative">
          <MagnifyingGlassIcon className="absolute left-2 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
          <Input
            placeholder="Search folders..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="h-8 pl-8 max-md:h-11"
            autoFocus
          />
        </div>
      </div>
      <div
        className="max-h-[300px] overflow-y-auto max-md:max-h-[55dvh] max-md:[overflow-wrap:anywhere] [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:border-2 [&::-webkit-scrollbar-thumb]:border-slate-100 [&::-webkit-scrollbar-thumb]:bg-slate-300 dark:[&::-webkit-scrollbar-thumb]:border-slate-800 dark:[&::-webkit-scrollbar-thumb]:bg-slate-600 [&::-webkit-scrollbar-track]:bg-slate-100 dark:[&::-webkit-scrollbar-track]:bg-slate-800 [&::-webkit-scrollbar]:w-2 max-md:[&_button]:min-h-11 max-md:[&_button]:px-0"
        onScroll={(e) =>
          handleInfiniteScroll(
            e,
            fetchNextPage,
            hasNextPage,
            isFetchingNextPage,
          )
        }
      >
        {(isBulkMode
          ? bulkHasFolders
          : Boolean(currentFolderId) || Boolean(onFolderSelect)) && (
          <button
            onClick={() => handleFolderSelect(null)}
            disabled={disabled || updateFolderMutation.isPending}
            className="flex w-full items-center justify-between border-b px-3 py-2 text-left text-sm transition-colors hover:bg-slate-50 disabled:opacity-50 dark:hover:bg-slate-800"
          >
            <div className="flex items-center gap-2">
              <Cross2Icon className="h-4 w-4 text-red-400" />
              <span>{onFolderSelect ? "No folder" : "Remove from folder"}</span>
            </div>
          </button>
        )}

        {isPhone && folders.length === 0 ? (
          isFetching || isTyping ? (
            <PhoneListSkeleton rows={3} />
          ) : (
            <PhoneListMessage>
              {isError ? "Couldn’t load folders." : "No folders found."}
            </PhoneListMessage>
          )
        ) : (isFetching || isTyping) && folders.length === 0 ? (
          <>
            {Array.from({ length: 8 }).map((_, index) => (
              <div
                key={`skeleton-${index}`}
                className="flex w-full items-center gap-2 px-3 py-2"
              >
                <Skeleton className="h-4 w-4" />
                <div className="flex flex-1 flex-col gap-1">
                  <Skeleton className="h-4 w-3/4" />
                  <Skeleton className="h-3 w-1/2" />
                </div>
              </div>
            ))}
          </>
        ) : folders.length === 0 ? (
          <div className="px-3 py-8 text-center text-sm text-slate-400">
            No folders found
          </div>
        ) : (
          <>
            {folders.map((folder) => {
              const isCurrentFolder =
                !isBulkMode && currentFolderId === folder.folder_id;
              return (
                <button
                  key={folder.folder_id}
                  onClick={() => handleFolderSelect(folder.folder_id)}
                  disabled={
                    disabled ||
                    isCurrentFolder ||
                    updateFolderMutation.isPending
                  }
                  className="flex w-full items-center justify-between px-3 py-2 text-left text-sm transition-colors hover:bg-slate-50 disabled:opacity-50 dark:hover:bg-slate-800"
                >
                  <div className="flex items-center gap-2">
                    <FolderIcon className="h-4 w-4 text-blue-400" />
                    <div className="flex flex-col">
                      <span>{folder.title}</span>
                      {folder.description && (
                        <span className="text-xs text-slate-400 max-md:text-[13px]">
                          {folder.description}
                        </span>
                      )}
                    </div>
                  </div>
                  {isCurrentFolder && (
                    <CheckIcon className="h-4 w-4 text-blue-400" />
                  )}
                </button>
              );
            })}
            {isFetchingNextPage && (
              <div className="flex items-center justify-center py-2">
                <ReloadIcon className="h-3 w-3 animate-spin text-slate-400" />
              </div>
            )}
          </>
        )}
      </div>
    </>
  );
  if (isPhone) {
    return (
      <Dialog open={open} onOpenChange={setOpen}>
        {trigger && <DialogTrigger asChild>{trigger}</DialogTrigger>}
        <DialogContent aria-describedby={undefined} className="px-4">
          <DialogTitle className="text-center">
            {onFolderSelect ? "Choose target folder" : "Move to folder"}
          </DialogTitle>
          {content}
        </DialogContent>
      </Dialog>
    );
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        {trigger ?? (
          <Button
            variant="ghost"
            size="icon"
            aria-label="Assign to folder"
            disabled={disabled}
            className={cn(
              "h-8 w-8",
              currentFolderId ? "text-blue-400" : "text-slate-400",
            )}
          >
            <FolderIcon className="h-4 w-4" />
          </Button>
        )}
      </PopoverTrigger>
      <PopoverContent
        // An open dialog blocks focus and wheel scrolling in anything outside it.
        container={dialogContainer}
        className={cn(
          "w-80 p-0",
          dialogContainer &&
            "flex max-h-[var(--radix-popover-content-available-height)] flex-col",
        )}
        align="end"
        onEscapeKeyDown={(e) => {
          if (dialogContainer) e.stopPropagation();
        }}
        onCloseAutoFocus={(e) => {
          if (!dialogContainer) e.preventDefault();
        }}
      >
        {content}
      </PopoverContent>
    </Popover>
  );
}

export { CredentialFolderSelector };
