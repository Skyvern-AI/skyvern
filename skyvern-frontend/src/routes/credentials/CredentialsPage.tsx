import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import {
  PhoneListSkeleton,
  PhoneListMessage,
} from "@/components/phone/PhoneList";
import { PHONE_SCROLL_ROW } from "@/components/phone/phoneStyles";
import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { CreatorDirectoryBoundary } from "@/components/CreatorDirectoryBoundary";
import { useDebounce } from "use-debounce";
import { Button } from "@/components/ui/button";
import { TableSearchInput } from "@/components/TableSearchInput";
import { CardStackIcon, LockClosedIcon, PlusIcon } from "@radix-ui/react-icons";
import {
  CredentialModalTypes,
  useCredentialModalState,
} from "./useCredentialModalState";
import { CredentialsModal } from "./CredentialsModal";
import { CredentialsList } from "./CredentialsList";
import { BitwardenCredentialsList } from "./BitwardenCredentialsList";
import { OnePasswordCredentialsList } from "./OnePasswordCredentialsList";
import { useBackgroundCredentialTest } from "./useBackgroundCredentialTest";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { KeyIcon } from "@/components/icons/KeyIcon";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { CredentialsTotpTab } from "./CredentialsTotpTab";
import { useSearchParams } from "react-router-dom";
import { FolderIcon } from "@/components/icons/FolderIcon";
import { getUniqueSlugForFolder } from "@/util/folderSlug";
import { cn } from "@/util/utils";
import CloudContext from "@/store/CloudContext";
import { useCredentialFoldersQuery } from "./hooks/useCredentialFoldersQuery";
import { CredentialFolderCard } from "./CredentialFolderCard";
import { CreateCredentialFolderDialog } from "./CreateCredentialFolderDialog";
import { ViewAllCredentialFoldersDialog } from "./ViewAllCredentialFoldersDialog";
import type { CredentialFolder } from "./types/credentialFolderTypes";

const subHeaderText =
  "Securely store your passwords, credit cards, secrets, and manage incoming 2FA codes and magic links for your agents.";

const TAB_VALUES = [
  "passwords",
  "creditCards",
  "secrets",
  "twoFactor",
  "magicLinks",
] as const;
type TabValue = (typeof TAB_VALUES)[number];
const DEFAULT_TAB: TabValue = "passwords";

function CredentialsPageContent() {
  const isPhone = useIsBelowMd();
  const { openModal } = useCredentialModalState();
  const { startBackgroundTest } = useBackgroundCredentialTest();
  const isCloud = useContext(CloudContext);
  const [search, setSearch] = useState("");
  const [debouncedSearch] = useDebounce(search, 250);
  const [searchParams, setSearchParams] = useSearchParams();
  const tabParam = searchParams.get("tab");
  const matchedTab = TAB_VALUES.find((tab) => tab === tabParam);
  const activeTab: TabValue = matchedTab ?? DEFAULT_TAB;
  const isIncomingCodesTab =
    activeTab === "twoFactor" || activeTab === "magicLinks";
  const tabScrollContainerRef = useRef<HTMLDivElement | null>(null);
  const tabTriggerRefs = useRef<Record<TabValue, HTMLButtonElement | null>>({
    passwords: null,
    creditCards: null,
    secrets: null,
    twoFactor: null,
    magicLinks: null,
  });

  const scrollActiveTabIntoView = useCallback(() => {
    const activeTabTrigger = tabTriggerRefs.current[activeTab];
    const scrollContainer = tabScrollContainerRef.current;
    if (!activeTabTrigger || !scrollContainer) {
      return;
    }

    const triggerRect = activeTabTrigger.getBoundingClientRect();
    const containerRect = scrollContainer.getBoundingClientRect();
    const triggerLeft =
      triggerRect.left - containerRect.left + scrollContainer.scrollLeft;
    const triggerRight = triggerLeft + triggerRect.width;
    const inset = isPhone ? 16 : 0;
    const visibleLeft = scrollContainer.scrollLeft + inset;
    const visibleRight =
      scrollContainer.scrollLeft + containerRect.width - inset;

    if (triggerLeft < visibleLeft) {
      scrollContainer.scrollLeft = triggerLeft - inset;
    } else if (triggerRight > visibleRight) {
      scrollContainer.scrollLeft = triggerRight - containerRect.width + inset;
    }
  }, [activeTab, isPhone]);

  useLayoutEffect(() => {
    scrollActiveTabIntoView();
  }, [scrollActiveTabIntoView]);

  useEffect(() => {
    if (
      typeof window === "undefined" ||
      typeof window.requestAnimationFrame !== "function"
    ) {
      return;
    }

    let animationFrameId: number | null = null;
    const handleResize = () => {
      if (animationFrameId !== null) {
        window.cancelAnimationFrame(animationFrameId);
      }

      animationFrameId = window.requestAnimationFrame(() => {
        animationFrameId = null;
        const scrollContainer = tabScrollContainerRef.current;
        if (
          !scrollContainer ||
          scrollContainer.scrollWidth <= scrollContainer.clientWidth
        ) {
          return;
        }
        scrollActiveTabIntoView();
      });
    };

    window.addEventListener("resize", handleResize);
    return () => {
      window.removeEventListener("resize", handleResize);
      if (animationFrameId !== null) {
        window.cancelAnimationFrame(animationFrameId);
      }
    };
  }, [scrollActiveTabIntoView]);

  useEffect(() => {
    if (tabParam && !matchedTab) {
      const params = new URLSearchParams(searchParams);
      params.set("tab", DEFAULT_TAB);
      setSearchParams(params, { replace: true });
    }
  }, [tabParam, matchedTab, searchParams, setSearchParams]);

  function handleTabChange(value: string) {
    const nextTab = TAB_VALUES.find((tab) => tab === value) ?? DEFAULT_TAB;
    const params = new URLSearchParams(searchParams);
    params.set("tab", nextTab);
    setSearchParams(params, { replace: true });
  }

  const folderSlug = searchParams.get("folder");
  const [isCreateFolderOpen, setIsCreateFolderOpen] = useState(false);
  const [isViewAllFoldersOpen, setIsViewAllFoldersOpen] = useState(false);

  // Load a generous page so the slug map covers every folder a user can pick
  // from "View all" or a shared ?folder= URL, not just the recent few.
  const {
    data: allFolders = [],
    isLoading: isFoldersLoading,
    isError: isFoldersError,
  } = useCredentialFoldersQuery({ page_size: 100 });

  const slugToFolderMap = useMemo(() => {
    const map = new Map<string, CredentialFolder>();
    for (const folder of allFolders) {
      map.set(getUniqueSlugForFolder(folder, allFolders), folder);
    }
    return map;
  }, [allFolders]);

  // selectedFolderId is derived from the ?folder= slug (handles collision suffixes)
  const selectedFolderId = useMemo(() => {
    if (!folderSlug) return null;
    const mapped = slugToFolderMap.get(folderSlug)?.folder_id;
    if (mapped) return mapped;
    // A ?folder= value that isn't a known slug may be the id of a folder past
    // the loaded page; treat a credential-folder id as the filter directly.
    return folderSlug.startsWith("cfld_") ? folderSlug : null;
  }, [folderSlug, slugToFolderMap]);

  // While a deep-linked ?folder= slug is still resolving, hold the credential
  // lists so the unfiltered bank doesn't flash before the filter applies.
  const isResolvingFolder = Boolean(folderSlug) && isFoldersLoading;

  // Drop a stale ?folder= slug (deleted/renamed folder) once folders have loaded
  useEffect(() => {
    if (
      folderSlug &&
      !selectedFolderId &&
      allFolders.length > 0 &&
      !isFoldersLoading
    ) {
      const params = new URLSearchParams(searchParams);
      params.delete("folder");
      setSearchParams(params, { replace: true });
    }
  }, [
    folderSlug,
    selectedFolderId,
    allFolders.length,
    isFoldersLoading,
    searchParams,
    setSearchParams,
  ]);

  // Writes the ?folder= slug while preserving the ?tab= param so the folder
  // filter persists across tab switches.
  const setSelectedFolderId = useCallback(
    (folderId: string | null) => {
      const params = new URLSearchParams(searchParams);
      if (folderId) {
        const folder = allFolders.find((f) => f.folder_id === folderId);
        // Fall back to the folder id as the slug when the folder is past the
        // loaded page, so selecting it from "View all" still deep-links.
        params.set(
          "folder",
          folder ? getUniqueSlugForFolder(folder, allFolders) : folderId,
        );
        setSearchParams(params, { replace: true });
        return;
      }
      params.delete("folder");
      setSearchParams(params, { replace: true });
    },
    [searchParams, allFolders, setSearchParams],
  );

  const recentFolders = useMemo(() => {
    return [...allFolders]
      .sort(
        (a, b) =>
          new Date(b.modified_at).getTime() - new Date(a.modified_at).getTime(),
      )
      .slice(0, 5);
  }, [allFolders]);

  const addMenu = (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger asChild>
        <Button className="max-md:h-11">
          <PlusIcon className="mr-2 size-6 max-md:size-4" /> Add
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent className="w-48">
        <DropdownMenuItem
          onSelect={() => {
            openModal(CredentialModalTypes.PASSWORD);
          }}
          className="cursor-pointer"
        >
          <KeyIcon className="mr-2 size-4" />
          Password
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() => {
            openModal(CredentialModalTypes.CREDIT_CARD);
          }}
          className="cursor-pointer"
        >
          <CardStackIcon className="mr-2 size-4" />
          Credit Card
        </DropdownMenuItem>
        <DropdownMenuItem
          onSelect={() => {
            openModal(CredentialModalTypes.SECRET);
          }}
          className="cursor-pointer"
        >
          <LockClosedIcon className="mr-2 size-4" />
          Secret
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
  const folderCards = recentFolders.map((folder) => (
    <CredentialFolderCard
      key={folder.folder_id}
      folder={folder}
      isSelected={selectedFolderId === folder.folder_id}
      onClick={() =>
        setSelectedFolderId(
          selectedFolderId === folder.folder_id ? null : folder.folder_id,
        )
      }
    />
  ));

  return (
    <div className="space-y-5 max-md:space-y-3 max-md:[overflow-wrap:anywhere]">
      {isPhone ? (
        <header className="space-y-2">
          <div className="flex items-center justify-between">
            <h1 className="text-2xl font-semibold">Credentials</h1>
            {addMenu}
          </div>
          <p className="text-sm text-muted-foreground">
            Manage logins, cards and secrets for your agents.
          </p>
        </header>
      ) : (
        <>
          <h1 className="text-2xl">Credentials</h1>
          <div className="flex items-center justify-between">
            <div className="w-96 text-sm text-neutral-600 dark:text-slate-300">
              {subHeaderText}
            </div>
            {addMenu}
          </div>
        </>
      )}

      <div
        className={cn(
          "space-y-4 max-md:space-y-1",
          isIncomingCodesTab && "hidden",
        )}
      >
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-3">
            <h2 className="text-lg font-semibold max-md:text-sm max-md:font-medium">
              Folders
            </h2>
            <Button
              variant="link"
              size="sm"
              className="h-auto p-0 text-blue-600 dark:text-blue-400 max-md:min-h-10 max-md:text-[13px]"
              onClick={() => setIsCreateFolderOpen(true)}
            >
              + New folder
            </Button>
          </div>
          {allFolders.length > 5 && (
            <Button
              variant="link"
              size="sm"
              className="text-blue-600 dark:text-blue-400 max-md:h-10 max-md:px-0 max-md:text-[13px]"
              onClick={() => setIsViewAllFoldersOpen(true)}
            >
              View all
            </Button>
          )}
        </div>

        {isPhone ? (
          isFoldersLoading ? (
            <PhoneListSkeleton rows={1} />
          ) : isFoldersError ? (
            <PhoneListMessage>Couldn’t load folders.</PhoneListMessage>
          ) : recentFolders.length > 0 ? (
            <div className={cn("flex items-center gap-2", PHONE_SCROLL_ROW)}>
              {folderCards}
            </div>
          ) : null
        ) : isFoldersLoading ? (
          <div className="grid grid-cols-5 gap-4">
            {Array.from({ length: 5 }).map((_, i) => (
              <div
                key={i}
                className="h-24 animate-pulse rounded-lg border border-slate-200 bg-slate-elevation1 dark:border-slate-700"
              />
            ))}
          </div>
        ) : recentFolders.length > 0 ? (
          <div className="grid grid-cols-5 gap-4">{folderCards}</div>
        ) : (
          <div className="rounded-lg border border-slate-200 bg-slate-elevation1 py-6 text-center dark:border-slate-700">
            <div className="mx-auto max-w-md">
              <FolderIcon className="mx-auto mb-3 h-10 w-10 text-blue-400 opacity-50" />
              <h3 className="mb-2 text-slate-900 dark:text-slate-100">
                Organize Your Credentials with Folders
              </h3>
              <p className="mb-4 text-sm text-slate-500 dark:text-slate-400">
                Keep your credentials organized by creating folders. Group
                related credentials together by project, team, or environment
                for easier management.
              </p>
              <Button
                variant="link"
                size="sm"
                className="h-auto p-0 text-blue-600 dark:text-blue-400 max-md:min-h-10 max-md:text-[13px]"
                onClick={() => setIsCreateFolderOpen(true)}
              >
                <PlusIcon className="mr-2 h-4 w-4" />
                Create Your First Folder
              </Button>
            </div>
          </div>
        )}
      </div>

      <Tabs
        value={activeTab}
        className="space-y-4"
        onValueChange={handleTabChange}
      >
        <div className="flex flex-wrap items-center justify-between gap-4 max-md:gap-3">
          <div
            ref={tabScrollContainerRef}
            className={cn("flex md:overflow-visible", PHONE_SCROLL_ROW)}
          >
            <TabsList className="bg-slate-elevation1 max-md:h-auto max-md:w-max max-md:[&>button]:h-10 max-md:[&>button]:px-2.5">
              <TabsTrigger
                ref={(trigger) => {
                  tabTriggerRefs.current.passwords = trigger;
                }}
                value="passwords"
              >
                Passwords
              </TabsTrigger>
              <TabsTrigger
                ref={(trigger) => {
                  tabTriggerRefs.current.creditCards = trigger;
                }}
                value="creditCards"
              >
                Credit Cards
              </TabsTrigger>
              <TabsTrigger
                ref={(trigger) => {
                  tabTriggerRefs.current.secrets = trigger;
                }}
                value="secrets"
              >
                Secrets
              </TabsTrigger>
              <TabsTrigger
                ref={(trigger) => {
                  tabTriggerRefs.current.twoFactor = trigger;
                }}
                value="twoFactor"
              >
                2FA
              </TabsTrigger>
              <TabsTrigger
                ref={(trigger) => {
                  tabTriggerRefs.current.magicLinks = trigger;
                }}
                value="magicLinks"
              >
                Magic Links
              </TabsTrigger>
            </TabsList>
          </div>
          <div className="flex items-center gap-3 max-md:w-full max-md:flex-wrap max-md:gap-1 max-md:empty:hidden">
            {selectedFolderId && !isIncomingCodesTab && (
              <Button
                variant="link"
                size="sm"
                className="h-auto p-0 text-blue-600 dark:text-blue-400 max-md:min-h-10 max-md:text-[13px]"
                onClick={() => setSelectedFolderId(null)}
              >
                View all credentials
              </Button>
            )}
            {!isIncomingCodesTab && (
              <TableSearchInput
                value={search}
                onChange={setSearch}
                placeholder="Search credentials…"
                className="w-72 max-md:w-full"
                maxLength={200}
              />
            )}
          </div>
        </div>

        <TabsContent value="passwords" className="space-y-4">
          <CredentialsList
            filter="password"
            search={debouncedSearch}
            folderId={selectedFolderId}
            isResolvingFolder={isResolvingFolder}
            folders={allFolders}
            onStartBackgroundTest={startBackgroundTest}
          />
          <OnePasswordCredentialsList
            search={debouncedSearch}
            folderId={selectedFolderId}
          />
          <BitwardenCredentialsList
            search={debouncedSearch}
            folderId={selectedFolderId}
          />
        </TabsContent>

        <TabsContent value="creditCards" className="space-y-4">
          <CredentialsList
            filter="credit_card"
            search={debouncedSearch}
            folderId={selectedFolderId}
            isResolvingFolder={isResolvingFolder}
            folders={allFolders}
            onStartBackgroundTest={startBackgroundTest}
          />
        </TabsContent>

        <TabsContent value="secrets" className="space-y-4">
          <CredentialsList
            filter="secret"
            search={debouncedSearch}
            folderId={selectedFolderId}
            isResolvingFolder={isResolvingFolder}
            folders={allFolders}
            onStartBackgroundTest={startBackgroundTest}
          />
        </TabsContent>

        <TabsContent value="twoFactor" className="space-y-4">
          <CredentialsTotpTab />
        </TabsContent>

        <TabsContent value="magicLinks" className="space-y-4">
          <CredentialsTotpTab variant="magicLink" />
        </TabsContent>
      </Tabs>
      <CredentialsModal onStartBackgroundTest={startBackgroundTest} />

      <CreateCredentialFolderDialog
        open={isCreateFolderOpen}
        onOpenChange={setIsCreateFolderOpen}
      />
      <ViewAllCredentialFoldersDialog
        open={isViewAllFoldersOpen}
        onOpenChange={setIsViewAllFoldersOpen}
        selectedFolderId={selectedFolderId}
        onFolderSelect={setSelectedFolderId}
      />

      {/* Self-hosted only: the vault depends on the server's configuration. */}
      {!isIncomingCodesTab && !isCloud && (
        <div className="mt-8 border-t border-slate-700 pt-4">
          <div className="text-sm italic text-neutral-600 dark:text-slate-400">
            <strong>Note:</strong> Credentials are stored in the vault that your
            Skyvern server&apos;s <code>CREDENTIAL_VAULT_TYPE</code> selects:
            encrypted files on the server by default. See{" "}
            <a
              href="https://docs.skyvern.com/reference/configuration#credentials-and-encryption"
              target="_blank"
              rel="noopener noreferrer"
              className="text-blue-400 underline hover:text-blue-300"
            >
              Credentials and encryption
            </a>{" "}
            for the other options.
          </div>
        </div>
      )}
    </div>
  );
}

function CredentialsPage() {
  return (
    <CreatorDirectoryBoundary>
      <CredentialsPageContent />
    </CreatorDirectoryBoundary>
  );
}

export { CredentialsPage };
