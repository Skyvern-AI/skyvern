import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneList,
  PhoneListMessage,
  PhoneListSkeleton,
} from "@/components/phone/PhoneList";
import type { CredentialFolder } from "./types/credentialFolderTypes";
import { Skeleton } from "@/components/ui/skeleton";
import { useRowSelection } from "@/hooks/useRowSelection";
import { CredentialItem } from "./CredentialItem";
import { CredentialsBulkBar } from "./CredentialsBulkBar";
import { useCredentialsQuery } from "@/routes/workflows/hooks/useCredentialsQuery";
import { SimplePagination } from "@/components/ui/pagination";
import { useState } from "react";

type CredentialFilter = "password" | "credit_card" | "secret";

type Props = {
  folders?: CredentialFolder[];
  filter?: CredentialFilter;
  search?: string;
  folderId?: string | null;
  isResolvingFolder?: boolean;
  onStartBackgroundTest?: (
    credentialId: string,
    url: string,
    userContext?: string,
  ) => void;
};

const EMPTY_MESSAGE: Record<CredentialFilter, string> = {
  password: "No password credentials stored yet.",
  credit_card: "No credit cards stored yet.",
  secret: "No secrets stored yet.",
};

const PAGE_SIZE = 25;

function CredentialsList({
  filter,
  folders,
  search,
  folderId,
  isResolvingFolder,
  onStartBackgroundTest,
}: Props = {}) {
  const isPhone = useIsBelowMd();
  const trimmedSearch = search?.trim() ?? "";
  const [page, setPage] = useState(1);
  const [prevSearch, setPrevSearch] = useState(trimmedSearch);
  const [prevFolderId, setPrevFolderId] = useState(folderId);

  // Reset to page 1 synchronously when the search or folder filter changes —
  // avoids the extra fetch with the stale page that a post-render effect would trigger.
  if (prevSearch !== trimmedSearch || prevFolderId !== folderId) {
    setPrevSearch(trimmedSearch);
    setPrevFolderId(folderId);
    setPage(1);
  }

  const {
    data: credentials,
    isLoading,
    isError,
  } = useCredentialsQuery({
    page,
    page_size: PAGE_SIZE,
    credential_type: filter,
    search: trimmedSearch || undefined,
    folder_id: folderId || undefined,
    // Hold the query until a deep-linked ?folder= slug resolves, so the
    // unfiltered credential bank doesn't flash before the filter applies.
    enabled: !isResolvingFolder,
  });

  const [isBulkOperating, setIsBulkOperating] = useState(false);
  const {
    selected,
    selectedItems: selectedCredentials,
    isSelected,
    allSelected,
    toggleSelectAll,
    handleSelect,
    clearSelection,
    replaceSelection,
  } = useRowSelection({
    items: credentials ?? [],
    getId: (credential) => credential.credential_id,
    resetKey: JSON.stringify([page, trimmedSearch, folderId ?? null]),
  });

  if (isResolvingFolder || isLoading) {
    if (isPhone) return <PhoneListSkeleton />;
    return (
      <div className="space-y-5">
        <Skeleton className="h-20 w-full" />
        <Skeleton className="h-20 w-full" />
      </div>
    );
  }

  if (isPhone && isError)
    return <PhoneListMessage>Couldn’t load credentials.</PhoneListMessage>;
  if (!credentials) {
    return null;
  }

  if (credentials.length === 0 && page === 1) {
    const emptyMessage = trimmedSearch
      ? `No credentials match “${trimmedSearch}”.`
      : filter
        ? EMPTY_MESSAGE[filter]
        : "No credentials stored yet.";
    if (isPhone) return <PhoneListMessage>{emptyMessage}</PhoneListMessage>;
    return (
      <div className="rounded-md border border-slate-700 bg-slate-elevation1 p-6 text-sm text-neutral-600 dark:text-slate-300">
        {emptyMessage}
      </div>
    );
  }

  const hasNextPage = credentials.length === PAGE_SIZE;
  const items = credentials.map((credential, index) => (
    <CredentialItem
      key={credential.credential_id}
      credential={credential}
      folderName={
        isPhone && credential.folder_id
          ? folders?.find((folder) => folder.folder_id === credential.folder_id)
              ?.title
          : undefined
      }
      onStartBackgroundTest={onStartBackgroundTest}
      index={index}
      selected={isSelected(credential.credential_id)}
      hasSelection={
        isPhone ? selectedCredentials.length > 0 : selected.size > 0
      }
      onSelect={handleSelect}
    />
  ));

  return (
    <div className="space-y-5">
      {isPhone && !items.length ? (
        <PhoneListMessage>No more credentials.</PhoneListMessage>
      ) : isPhone ? (
        <PhoneList>{items}</PhoneList>
      ) : (
        <div className="space-y-5">{items}</div>
      )}
      {(page > 1 || hasNextPage) && (
        <SimplePagination
          page={page}
          hasNext={hasNextPage}
          onPageChange={setPage}
        />
      )}
      {selectedCredentials.length > 0 && (
        <CredentialsBulkBar
          selectedCredentials={selectedCredentials}
          isOperating={isBulkOperating}
          onOperatingChange={setIsBulkOperating}
          onSelectAll={allSelected ? undefined : toggleSelectAll}
          onClear={clearSelection}
          onReplaceSelection={replaceSelection}
        />
      )}
    </div>
  );
}

export { CredentialsList };
