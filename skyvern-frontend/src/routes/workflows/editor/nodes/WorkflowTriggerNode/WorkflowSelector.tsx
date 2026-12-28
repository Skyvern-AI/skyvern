import { useState, useRef, useEffect, useMemo } from "react";
import { ChevronDownIcon, ReloadIcon } from "@radix-ui/react-icons";
import { Skeleton } from "@/components/ui/skeleton";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useDebounce } from "use-debounce";
import { WorkflowApiResponse } from "@/routes/workflows/types/workflowTypes";
import { isConcreteWpid } from "./types";
import { handleInfiniteScroll } from "@/util/utils";

const PAGE_SIZE = 10;

interface WorkflowSelectorProps {
  nodeId: string;
  value: string;
  onChange: (value: string) => void;
  workflowTitle: string;
  onTitleChange: (title: string) => void;
  excludeWorkflowPermanentId?: string;
  placeholder?: string;
}

function WorkflowSelector({
  nodeId,
  value,
  onChange,
  workflowTitle,
  onTitleChange,
  excludeWorkflowPermanentId,
  placeholder = "Select an agent to trigger...",
}: WorkflowSelectorProps) {
  const [open, setOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedSearch] = useDebounce(searchQuery, 300);
  const credentialGetter = useCredentialGetter();
  const containerRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const dropdownRef = useRef<HTMLDivElement>(null);
  const isTyping = searchQuery !== debouncedSearch;

  // Attach native wheel listener to stop propagation to React Flow canvas
  useEffect(() => {
    const el = dropdownRef.current;
    if (!el) return;
    const handler = (e: WheelEvent) => {
      e.stopPropagation();
    };
    el.addEventListener("wheel", handler, { passive: false });
    return () => el.removeEventListener("wheel", handler);
  }, [open]);

  const { data, fetchNextPage, hasNextPage, isFetchingNextPage, isFetching } =
    useInfiniteQuery<Array<WorkflowApiResponse>>({
      queryKey: ["workflows", "selector", debouncedSearch],
      queryFn: async ({ pageParam = 1 }) => {
        const client = await getClient(credentialGetter);
        const params = new URLSearchParams();
        params.append("page", String(pageParam));
        params.append("page_size", String(PAGE_SIZE));
        params.append("only_workflows", "true");
        if (debouncedSearch) {
          params.append("search_key", debouncedSearch);
        }
        return client
          .get("/workflows", { params })
          .then((response) => response.data);
      },
      getNextPageParam: (lastPage, allPages) => {
        if (lastPage.length === PAGE_SIZE) {
          return allPages.length + 1;
        }
        return undefined;
      },
      initialPageParam: 1,
      enabled: open,
    });

  const workflows = useMemo(() => {
    const all = data?.pages.flatMap((page) => page) ?? [];
    if (excludeWorkflowPermanentId) {
      return all.filter(
        (w) => w.workflow_permanent_id !== excludeWorkflowPermanentId,
      );
    }
    return all;
  }, [data, excludeWorkflowPermanentId]);

  const hasSelection = isConcreteWpid(value) && workflowTitle.length > 0;

  const handleToggle = () => {
    if (open) {
      setOpen(false);
      setSearchQuery("");
    } else {
      setOpen(true);
      setSearchQuery("");
      setTimeout(() => inputRef.current?.focus(), 0);
    }
  };

  const handleSelect = (workflow: WorkflowApiResponse) => {
    onChange(workflow.workflow_permanent_id);
    onTitleChange(workflow.title);
    setOpen(false);
    setSearchQuery("");
  };

  const handleClear = () => {
    onChange("");
    onTitleChange("");
    setOpen(true);
    setSearchQuery("");
    setTimeout(() => inputRef.current?.focus(), 0);
  };

  return (
    <div
      ref={containerRef}
      className="nopan relative"
      onBlur={(e) => {
        if (!containerRef.current?.contains(e.relatedTarget as Node)) {
          setOpen(false);
          setSearchQuery("");
        }
      }}
    >
      {/* Display area: always shows title + wpid or placeholder */}
      <div
        className="flex w-full cursor-pointer items-center rounded-md border border-input bg-transparent text-xs shadow-sm"
        onClick={handleToggle}
      >
        <div className="min-w-0 flex-1 truncate px-3 py-2">
          {hasSelection ? (
            <>
              <span className="text-tertiary-foreground">{workflowTitle}</span>
              <span className="ml-1.5 text-muted-foreground dark:text-slate-500">
                [{value}]
              </span>
            </>
          ) : value ? (
            <span className="text-tertiary-foreground">{value}</span>
          ) : (
            <span className="text-muted-foreground">{placeholder}</span>
          )}
        </div>
        <div className="flex items-center gap-1 pr-2">
          {hasSelection && (
            <button
              type="button"
              className="rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-tertiary-foreground dark:text-slate-500"
              onClick={(e) => {
                e.stopPropagation();
                handleClear();
              }}
            >
              <svg
                width="12"
                height="12"
                viewBox="0 0 15 15"
                fill="none"
                xmlns="http://www.w3.org/2000/svg"
              >
                <path
                  d="M11.7816 4.03157C12.0062 3.80702 12.0062 3.44295 11.7816 3.2184C11.5571 2.99385 11.193 2.99385 10.9685 3.2184L7.50005 6.68682L4.03164 3.2184C3.80708 2.99385 3.44301 2.99385 3.21846 3.2184C2.99391 3.44295 2.99391 3.80702 3.21846 4.03157L6.68688 7.49999L3.21846 10.9684C2.99391 11.193 2.99391 11.557 3.21846 11.7816C3.44301 12.0061 3.80708 12.0061 4.03164 11.7816L7.50005 8.31316L10.9685 11.7816C11.193 12.0061 11.5571 12.0061 11.7816 11.7816C12.0062 11.557 12.0062 11.193 11.7816 10.9684L8.31322 7.49999L11.7816 4.03157Z"
                  fill="currentColor"
                  fillRule="evenodd"
                  clipRule="evenodd"
                />
              </svg>
            </button>
          )}
          <ChevronDownIcon
            className={`size-4 text-muted-foreground transition-transform dark:text-slate-500 ${open ? "rotate-180" : ""}`}
          />
        </div>
      </div>

      {/* Dropdown */}
      {open && (
        <div
          ref={dropdownRef}
          className="absolute z-50 mt-1 w-full overflow-hidden rounded-md border border-border bg-muted shadow-lg dark:border-slate-600"
          onMouseDown={(e) => e.preventDefault()}
        >
          {/* Search input */}
          <div className="border-b border-border px-3 py-2 dark:border-slate-600">
            <input
              ref={inputRef}
              id={`workflow-selector-${nodeId}`}
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search agents..."
              className="w-full bg-transparent text-xs text-tertiary-foreground placeholder:text-muted-foreground focus-visible:outline-none"
            />
          </div>
          {/* Results */}
          <div
            className="max-h-[300px] overflow-y-auto"
            onScroll={(e) =>
              handleInfiniteScroll(
                e,
                fetchNextPage,
                hasNextPage,
                isFetchingNextPage,
              )
            }
          >
            {(isFetching || isTyping) && workflows.length === 0 ? (
              <>
                {Array.from({ length: 5 }).map((_, index) => (
                  <div
                    key={`skeleton-${index}`}
                    className="flex w-full flex-col gap-1 px-3 py-2"
                  >
                    <Skeleton className="h-3.5 w-3/4" />
                    <Skeleton className="h-3 w-1/2" />
                  </div>
                ))}
              </>
            ) : workflows.length === 0 ? (
              <div className="px-3 py-3 text-xs text-muted-foreground dark:text-slate-500">
                No agents found.
              </div>
            ) : (
              <>
                {workflows.map((workflow) => {
                  const isSelected = value === workflow.workflow_permanent_id;
                  return (
                    <button
                      key={workflow.workflow_permanent_id}
                      type="button"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => handleSelect(workflow)}
                      className={`flex w-full flex-col gap-0.5 px-3 py-2 text-left text-xs transition-colors hover:bg-muted dark:hover:bg-slate-700 ${
                        isSelected ? "bg-muted dark:bg-slate-700" : ""
                      }`}
                    >
                      <span className="font-medium text-foreground dark:text-slate-200">
                        {workflow.title}
                      </span>
                      <span className="text-muted-foreground dark:text-slate-500">
                        {workflow.workflow_permanent_id}
                      </span>
                    </button>
                  );
                })}
                {isFetchingNextPage && (
                  <div className="flex items-center justify-center py-2">
                    <ReloadIcon className="h-3 w-3 animate-spin text-muted-foreground" />
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export { WorkflowSelector };
