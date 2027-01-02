import { Skeleton } from "@/components/ui/skeleton";
import {
  EMBER_RUN_CREATOR,
  useWorkflowCreatorDirectory,
} from "@/store/WorkflowCreatorContext";

type Props = {
  createdBy: string | null | undefined;
  // The member who asked Ember to start the run; only set when Ember started it.
  requestedBy?: string | null;
  // Shown when there is no creator; table cells leave it unset and stay blank.
  placeholder?: string;
};

function WorkflowCreatorLabel({ createdBy, requestedBy, placeholder }: Props) {
  const { resolveMemberName, isSettled } = useWorkflowCreatorDirectory();
  const isEmber = createdBy === EMBER_RUN_CREATOR;
  const requester =
    isEmber && requestedBy ? resolveMemberName(requestedBy) : null;
  // Non-member values: null for API-key creates and pre-attribution rows, "{org_id}_user" for the shared UI key.
  const name = isEmber
    ? (requester ?? "Ember")
    : createdBy === "curator" || createdBy === "skyvern_support"
      ? "Skyvern"
      : createdBy
        ? resolveMemberName(createdBy)
        : null;
  const pendingId = isEmber ? requestedBy : createdBy;

  // An id the directory has not finished loading is unknown, not unattributed.
  if (pendingId && !isSettled && (!name || (isEmber && !requester))) {
    return <Skeleton className="h-5 w-20" />;
  }
  if (!name) {
    return placeholder ? (
      <span className="text-muted-foreground">{placeholder}</span>
    ) : null;
  }
  if (requester) {
    // Two spans so a long name truncates while "(via Ember)" stays visible.
    return (
      <span
        className="flex min-w-0 gap-1 text-muted-foreground"
        title={`${requester} (via Ember)`}
      >
        <span className="min-w-0 truncate">{requester}</span>
        <span className="shrink-0">(via Ember)</span>
      </span>
    );
  }
  return (
    <span className="block truncate text-muted-foreground" title={name}>
      {name}
    </span>
  );
}

export { WorkflowCreatorLabel };
