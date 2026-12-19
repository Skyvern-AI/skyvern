import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import type { Edge } from "@xyflow/react";
import {
  ChevronRightIcon,
  CounterClockwiseClockIcon,
  MagicWandIcon,
} from "@radix-ui/react-icons";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import type { WorkflowVersion } from "../../hooks/useWorkflowVersionsQuery";
import { queryClient } from "@/api/QueryClient";
import { Button } from "@/components/ui/button";
import { humanizeBlockLabel } from "../../ember/blockLabel";
import { useEmberProposalStore } from "@/store/EmberProposalStore";
import { useWorkflowHasChangesStore } from "@/store/WorkflowHasChangesStore";
import { useWorkflowPanelStore } from "@/store/WorkflowPanelStore";
import { cn } from "@/util/utils";
import { ACCEPT_BUTTON_CLASS } from "../../ember/cards/cardLayout";
import {
  DuplicateWriteRows,
  ReviewCoverageBadge,
  humanizedList,
  reviewCoverageTag,
} from "../../ember/cards/ReviewEvidence";
import type { WorkflowBlock } from "../../types/workflowTypes";
import { apiWorkflowToSettings } from "../apiWorkflowToSettings";
import { getInitialParameters } from "../utils";
import { isWorkflowBlockNode, type AppNode } from "../nodes";
import { diffWorkflowVersions } from "../panels/workflowReviewDiff";
import {
  convertWorkflowReviewBaseline,
  reviewBaselineFromSaveData,
} from "../workflowVersionFromSaveData";
import { workflowBlockTitle } from "../nodes/types";
import {
  getElements,
  getWorkflowBlocks,
  workflowEffectiveDefaultEngine,
} from "../workflowEditorUtils";
import type { DocNoteItem } from "./buildDocTree";
import {
  buildDocProposal,
  type DocNoteChange,
  type DocProposal,
  type DocRemovedStep,
} from "./docProposal";
import { DocText } from "./DocText";
import { ReviewBlockChanges, ReviewStatusChip } from "../review/ReviewParts";
import type { DocGoToDetails } from "./WorkflowDocActionsContext";

const DocProposalContext = createContext<DocProposal | null>(null);

export const DocProposalProvider = DocProposalContext.Provider;

type DocHistoryActions = {
  restore: (version: WorkflowVersion) => void;
  exit: () => void;
};

const DocHistoryActionsContext = createContext<DocHistoryActions | null>(null);

// The Workspace's Version history actions, for the Doc's comparison card.
export const DocHistoryActionsProvider = DocHistoryActionsContext.Provider;

// A step Ember added and the user has not accepted yet: its tag is drawn dashed.
// eslint-disable-next-line react-refresh/only-export-components
export function useDocStepPending(node: AppNode | undefined): boolean {
  const proposal = useContext(DocProposalContext);
  return Boolean(
    proposal &&
    !proposal.history &&
    node &&
    isWorkflowBlockNode(node) &&
    proposal.marks.get(node.data.label) === "added",
  );
}

/** The saved keys a proposal changes on this step; empty unless it is marked Changed. */
// eslint-disable-next-line react-refresh/only-export-components
export function useDocStepChangedKeys(node: AppNode): string[] {
  const proposal = useContext(DocProposalContext);
  if (!proposal || !isWorkflowBlockNode(node)) return [];
  const label = node.data.label;
  return proposal.marks.get(label) === "changed"
    ? (proposal.changedKeys?.get(label) ?? [])
    : [];
}

/** Whether the pending proposal adds this step. */
// eslint-disable-next-line react-refresh/only-export-components
export function useDocStepAdded(node: AppNode): boolean {
  const proposal = useContext(DocProposalContext);
  return (
    Boolean(proposal) &&
    isWorkflowBlockNode(node) &&
    proposal!.marks.get(node.data.label) === "added"
  );
}

// The pending Ember proposal for this workflow, rendered from what Accept would save, or the
// Version history comparison, which takes precedence because the user opened it on purpose.
// eslint-disable-next-line react-refresh/only-export-components
export function useDocProposal(
  workflowId: string | null,
  liveNodes: AppNode[],
  liveEdges: Edge[],
): DocProposal | null {
  const pending = useEmberProposalStore((s) => s.proposal);
  const credentialGetter = useCredentialGetter();
  const orgId = useActiveOrgId();
  const getSaveData = useWorkflowHasChangesStore((s) => s.getSaveData);
  const panelData = useWorkflowPanelStore((s) => s.workflowPanelState.data);
  const historyFrom =
    panelData?.showComparison && panelData.mode !== "ember"
      ? panelData.version1
      : undefined;
  const historyTo = historyFrom ? panelData?.version2 : undefined;
  const history = useMemo(
    () =>
      historyFrom &&
      historyTo &&
      (!workflowId || historyTo.workflow_permanent_id === workflowId)
        ? { from: historyFrom, to: historyTo }
        : null,
    [historyFrom, historyTo, workflowId],
  );
  const forThisWorkflow =
    !history &&
    pending &&
    (!workflowId || pending.proposed.workflow_permanent_id === workflowId)
      ? pending
      : null;
  // The live canvas is the baseline only when nothing was staged on it.
  // Without a proposal there is nothing to compare, so the live graph is not serialized.
  const liveBaselineNodes =
    !forThisWorkflow || forThisWorkflow.baseline ? null : liveNodes;
  const proposed = history?.to ?? forThisWorkflow?.proposed;
  const stagedBaseline = forThisWorkflow?.baseline ?? null;
  // The chat republishes the proposal whenever its gate state changes, so these key on the proposal
  // itself; keying on the store object would re-run the baseline conversion on every republish.
  const liveBaseline = useMemo(() => {
    if (!proposed || stagedBaseline || history) return null;
    const saveData = getSaveData();
    return saveData ? reviewBaselineFromSaveData(saveData) : null;
  }, [proposed, stagedBaseline, history, getSaveData]);
  const elements = useMemo(() => {
    if (!proposed) return null;
    const { nodes, edges } = getElements(
      JSON.parse(
        JSON.stringify(proposed.workflow_definition?.blocks ?? []),
      ) as WorkflowBlock[],
      apiWorkflowToSettings(proposed),
      false,
      workflowEffectiveDefaultEngine(proposed, queryClient),
    );
    return { nodes, edges };
  }, [proposed]);
  const baselineBlocks = useMemo(
    () =>
      stagedBaseline
        ? (stagedBaseline.workflow_definition?.blocks ?? [])
        : liveBaseline
          ? (liveBaseline.workflow_definition?.blocks ?? [])
          : liveBaselineNodes
            ? getWorkflowBlocks(liveBaselineNodes, liveEdges)
            : [],
    [stagedBaseline, liveBaseline, liveBaselineNodes, liveEdges],
  );
  // Saved versions are already in block form, so a history comparison needs no conversion.
  const sourceBaseline = useMemo(() => {
    if (!proposed || history) return null;
    return (
      stagedBaseline ??
      liveBaseline ?? {
        ...proposed,
        workflow_definition: {
          ...proposed.workflow_definition,
          blocks: baselineBlocks as WorkflowBlock[],
        },
      }
    );
  }, [stagedBaseline, liveBaseline, proposed, history, baselineBlocks]);
  const [converted, setConverted] = useState<{
    source: WorkflowVersion;
    orgId: string | undefined;
    baseline?: WorkflowVersion;
    error?: string;
  } | null>(null);
  useEffect(() => {
    if (!sourceBaseline) return;
    const controller = new AbortController();
    void (async () => {
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const baseline = await convertWorkflowReviewBaseline(
          client,
          sourceBaseline,
          controller.signal,
        );
        if (!controller.signal.aborted)
          setConverted({ source: sourceBaseline, orgId, baseline });
      } catch (error) {
        if (!controller.signal.aborted)
          setConverted({
            source: sourceBaseline,
            orgId,
            error:
              error instanceof Error ? error.message : "Conversion failed.",
          });
      }
    })();
    return () => controller.abort();
  }, [sourceBaseline, credentialGetter, orgId]);
  const comparison =
    converted?.source === sourceBaseline && converted?.orgId === orgId
      ? converted
      : null;
  return useMemo(() => {
    if (!elements || !proposed || (!forThisWorkflow && !history)) return null;
    const proposedBlocks = getWorkflowBlocks(elements.nodes, elements.edges);
    const comparedBaseline = history?.from ?? comparison?.baseline;
    const baseline = comparedBaseline ?? proposed;
    return {
      ...buildDocProposal({
        nodes: elements.nodes,
        edges: elements.edges,
        proposedBlocks,
        baselineBlocks: comparedBaseline
          ? baseline.workflow_definition.blocks
          : proposedBlocks,
        diff: diffWorkflowVersions(baseline, proposed),
        review: forThisWorkflow?.review ?? null,
        tested: forThisWorkflow?.tested ?? false,
        description: proposed.description?.trim() ? proposed.description : null,
        parameters: getInitialParameters(proposed),
      }),
      history: history ?? undefined,
      comparisonPending: !history && !comparison,
      comparisonError: history ? undefined : comparison?.error,
    };
  }, [elements, proposed, forThisWorkflow, history, comparison]);
}

function plural(count: number, word: string) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

export function DocProposalCard({
  proposal,
  goTo,
}: {
  proposal: DocProposal;
  goTo: (nodeId: string, details?: DocGoToDetails) => void;
}) {
  const pending = useEmberProposalStore((s) => s.proposal);
  const historyActions = useContext(DocHistoryActionsContext);
  const history = proposal.history;
  const [open, setOpen] = useState(false);
  const [deciding, setDeciding] = useState(false);
  const idByLabel = new Map(
    proposal.nodes.flatMap((n) =>
      isWorkflowBlockNode(n) ? [[n.data.label, n.id] as const] : [],
    ),
  );
  const marked = [...proposal.marks.entries()].filter(([label]) =>
    idByLabel.has(label),
  );
  const added = marked.filter(([, mark]) => mark === "added").length;
  const changed = marked.length - added;
  const noteSteps = proposal.notes.size;
  const settingsChanges = proposal.settingsChanges.filter(
    (change) => change.key !== "description",
  );
  const summaryParts = [
    changed ? `${plural(changed, "step")} changed` : null,
    added ? `${added} added` : null,
    proposal.removed.length ? `${proposal.removed.length} removed` : null,
    proposal.inputs.length
      ? `${plural(proposal.inputs.length, "input")} changed`
      : null,
    noteSteps ? `notes on ${plural(noteSteps, "step")}` : null,
    settingsChanges.length
      ? `${plural(settingsChanges.length, "workflow setting")} changed`
      : null,
    proposal.descriptionChange
      ? `workflow description ${
          proposal.descriptionChange.after === null
            ? "removed"
            : proposal.descriptionChange.before === null
              ? "added"
              : "changed"
        }`
      : null,
  ].filter((part): part is string => part !== null);
  const decide = async (decision: "approve" | "reject") => {
    if (!pending || deciding) return;
    setDeciding(true);
    try {
      await pending.decide(decision);
    } finally {
      setDeciding(false);
    }
  };
  const locked = !pending?.actionable || deciding;
  const comparisonUnavailable =
    proposal.comparisonPending || Boolean(proposal.comparisonError);
  return (
    <section
      aria-label={history ? "Version comparison" : "Ember proposal"}
      className={cn(
        "mb-[18px] rounded-lg shadow-[0_1px_3px_rgba(0,0,0,0.12)]",
        history
          ? "bg-slate-elevation2"
          : "bg-[#F3EEF8] dark:bg-[rgba(183,147,218,.15)]",
      )}
    >
      {/* One line unless the title cannot sit beside the buttons; then they wrap below it. */}
      <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 px-3 py-[9px] text-[13.5px]">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex min-w-[200px] flex-1 basis-0 items-center gap-2.5 rounded-md text-left leading-[1.45] text-muted-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <ChevronRightIcon
            aria-hidden="true"
            className={cn(
              "size-3.5 shrink-0 text-[#8456A8] transition-transform dark:text-[#B793DA]",
              open && "rotate-90",
            )}
          />
          {history ? (
            <CounterClockwiseClockIcon
              aria-hidden="true"
              className="size-3.5 shrink-0"
            />
          ) : (
            <MagicWandIcon
              aria-hidden="true"
              className="size-3.5 shrink-0 text-[#8456A8] dark:text-[#B793DA]"
            />
          )}
          <span className="flex min-w-0 flex-col">
            <span className="flex items-center gap-1.5">
              <span className="font-[550] text-foreground">
                {history
                  ? `Version ${history.to.version} compared with version ${history.from.version}`
                  : "Proposed changes"}
              </span>
              {!history && (
                <span className="rounded-full border border-border bg-[hsl(0_0%_98.3%)] px-2 py-px text-[11.5px] font-semibold text-muted-foreground dark:bg-[hsl(222_50%_7.5%)]">
                  {proposal.tested ? "Tested" : "Untested"}
                </span>
              )}
            </span>
            {history ? (
              <span>
                {summaryParts.length > 0
                  ? `${summaryParts.join(" · ")} since version ${history.from.version}.`
                  : "No changes."}
              </span>
            ) : (
              !comparisonUnavailable &&
              summaryParts.length > 0 && (
                <span>{summaryParts.join(" · ")} by Ember.</span>
              )
            )}
          </span>
        </button>
        {history ? (
          historyActions && (
            <div className="ml-auto flex min-w-0 flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={historyActions.exit}
                title="Exit comparison"
                className="h-[29px] shrink-0 px-3 text-[13px]"
              >
                Keep current version
              </Button>
              {[history.from, history.to].map((version) => (
                <Button
                  key={version.version}
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => historyActions.restore(version)}
                  className="h-[29px] shrink-0 px-3 text-[13px]"
                >
                  Restore version {version.version}
                </Button>
              ))}
            </div>
          )
        ) : (
          <div className="ml-auto flex shrink-0 gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={locked}
              onClick={() => void decide("reject")}
              className="h-[29px] shrink-0 px-3 text-[13px]"
            >
              Reject
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={locked || !pending?.acceptable || comparisonUnavailable}
              onClick={() => void decide("approve")}
              className={cn(
                "h-[29px] shrink-0 px-3 text-[13px]",
                ACCEPT_BUTTON_CLASS,
              )}
            >
              Accept
            </Button>
          </div>
        )}
      </div>
      {proposal.comparisonPending && (
        <p role="status" className="px-3 pb-2 text-xs text-muted-foreground">
          Checking proposal changes…
        </p>
      )}
      {proposal.comparisonError && (
        <p role="alert" className="px-3 pb-2 text-xs text-destructive">
          Couldn't compare this proposal: {proposal.comparisonError}. Use the
          chat card to Accept or Reject.
        </p>
      )}
      {open && !comparisonUnavailable && (
        <div className="flex flex-col gap-1 border-t border-[#8456A8]/20 px-3 pb-2.5 pt-2 text-[13px] dark:border-[#B793DA]/20">
          {marked.map(([label, mark]) => (
            <button
              key={label}
              type="button"
              onClick={() => goTo(idByLabel.get(label)!, "proposal")}
              className="flex min-w-0 items-center gap-2 rounded text-left outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring"
            >
              <MarkChip history={Boolean(history)} mark={mark} />
              <span className="truncate" title={label}>
                {humanizeBlockLabel(label)}
              </span>
            </button>
          ))}
          {proposal.removed.map((step) => (
            <div key={step.label} className="flex min-w-0 items-center gap-2">
              <MarkChip history={Boolean(history)} mark="removed" />
              <span
                className="truncate text-muted-foreground line-through"
                title={step.label}
              >
                {humanizeBlockLabel(step.label)}
              </span>
            </div>
          ))}
          {proposal.descriptionChange && (
            <div className="flex flex-col gap-1 border-l-2 border-amber-500/50 pl-3">
              <MarkChip
                history={Boolean(history)}
                mark={
                  proposal.descriptionChange.before === null
                    ? "added"
                    : proposal.descriptionChange.after === null
                      ? "removed"
                      : "changed"
                }
              />
              {proposal.descriptionChange.before !== null && (
                <p className="text-muted-foreground line-through">
                  <DocText value={proposal.descriptionChange.before} />
                </p>
              )}
              {proposal.descriptionChange.after !== null && (
                <p className="text-muted-foreground">
                  <DocText value={proposal.descriptionChange.after} />
                </p>
              )}
            </div>
          )}
          {settingsChanges.length > 0 && (
            <div className="text-muted-foreground">
              <p>Workflow settings changed:</p>
              <ul className="ml-4 list-disc">
                {settingsChanges.map((change) => (
                  <li key={change.key}>
                    {change.label}: {change.before ?? "Not set"} →{" "}
                    {change.after ?? "Not set"}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {proposal.inputs.length > 0 && (
            <div className="text-muted-foreground">
              <p>Workflow inputs changed:</p>
              <ul className="ml-4 list-disc">
                {proposal.inputs.map((input) => (
                  <li key={input.key}>
                    <span className="inline-flex flex-wrap items-center gap-1.5">
                      <MarkChip
                        history={Boolean(history)}
                        mark={input.status === "new" ? "added" : input.status}
                      />
                      <code>{input.key}</code>
                      {input.detail && <span>({input.detail})</span>}
                    </span>
                    {input.changes.map((change) => (
                      <p key={change.key} className="ml-2">
                        {change.label}: {change.before ?? "Not set"} →{" "}
                        {change.after ?? "Not set"}
                      </p>
                    ))}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {proposal.review && (
            <div className="flex flex-col gap-1">
              {proposal.review.blocks.map((block) => {
                const tag = reviewCoverageTag(block, proposal.tested);
                return tag ? (
                  <div key={block.label} className="flex items-center gap-2">
                    <span>{humanizeBlockLabel(block.label)}</span>
                    <ReviewCoverageBadge label={tag} />
                  </div>
                ) : null;
              })}
              <DuplicateWriteRows groups={proposal.review.duplicateWrites} />
            </div>
          )}
          {proposal.keptNotes.length > 0 && (
            <p className="text-muted-foreground">
              Kept your notes on {humanizedList(proposal.keptNotes)}.
            </p>
          )}
          {proposal.keptDescriptions.length > 0 && (
            <p className="text-muted-foreground">
              Kept your descriptions on{" "}
              {humanizedList(proposal.keptDescriptions)}.
            </p>
          )}
        </div>
      )}
    </section>
  );
}

const MARK_CLASSES = {
  added:
    "border-[#8456A8]/30 bg-[#F3EEF8] text-[#8456A8] dark:border-[#B793DA]/30 dark:bg-[rgba(183,147,218,.15)] dark:text-[#B793DA]",
  changed:
    "border-amber-500/30 bg-amber-500/15 text-amber-700 dark:text-amber-300",
  removed: "border-red-500/30 bg-red-500/10 text-red-700 dark:text-red-400",
} as const;

const MARK_TEXT = { added: "Added", changed: "Changed", removed: "Removed" };

// A Version history comparison speaks the comparison canvas's vocabulary: its chips, colors and struck-through
// old values; an Ember proposal keeps its purple palette.
const HISTORY_STATUS = {
  added: "new",
  changed: "changed",
  removed: "removed",
} as const;

const HISTORY_BORDER = {
  added: "border-success",
  changed: "border-warning",
  removed: "border-dashed border-destructive",
} as const;

const PROPOSAL_BORDER = {
  added: "border-[#8456A8]/60 dark:border-[#B793DA]/60",
  changed: "border-amber-500/60",
  removed: "border-red-500/50",
} as const;

const HISTORY_STRIKE = "decoration-destructive decoration-2";

function useHistoryMarks(): boolean {
  return Boolean(useContext(DocProposalContext)?.history);
}

function markBorder(mark: keyof typeof MARK_CLASSES, history: boolean) {
  return cn(
    "border-l-2 pl-3",
    (history ? HISTORY_BORDER : PROPOSAL_BORDER)[mark],
  );
}

function MarkChip({
  mark,
  history,
}: {
  mark: keyof typeof MARK_CLASSES;
  history?: boolean;
}) {
  const historyFromContext = useHistoryMarks();
  if (history ?? historyFromContext)
    return (
      <ReviewStatusChip status={HISTORY_STATUS[mark]} className="self-start" />
    );
  return (
    <span
      className={cn(
        "inline-flex h-[18px] shrink-0 items-center rounded border px-1.5 text-[11px] font-semibold",
        MARK_CLASSES[mark],
      )}
    >
      {MARK_TEXT[mark]}
    </span>
  );
}

function RemovedStep({ step }: { step: DocRemovedStep }) {
  const history = useHistoryMarks();
  const title =
    workflowBlockTitle[step.blockType as keyof typeof workflowBlockTitle] ??
    step.blockType;
  return (
    <div
      data-doc-removed={step.label}
      className={cn("flex flex-col gap-1", markBorder("removed", history))}
    >
      {step.notes && (
        <p
          className={cn(
            "text-base leading-[1.55] text-muted-foreground line-through",
            history && HISTORY_STRIKE,
          )}
        >
          <DocText value={step.notes} />
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2 text-[12.5px]">
        <MarkChip mark="removed" />
        <span
          className={cn(
            "rounded bg-muted px-[7px] py-px font-semibold text-muted-foreground line-through",
            history && HISTORY_STRIKE,
          )}
        >
          {title}
        </span>
        <span
          className={cn(
            "text-muted-foreground line-through",
            history && HISTORY_STRIKE,
          )}
        >
          {step.label}
        </span>
      </div>
      {step.trailingNotes && (
        <p
          className={cn(
            "text-base leading-[1.55] text-muted-foreground line-through",
            history && HISTORY_STRIKE,
          )}
        >
          <DocText value={step.trailingNotes} />
        </p>
      )}
    </div>
  );
}

function RemovedNote({ change }: { change: DocNoteChange }) {
  const history = useHistoryMarks();
  return (
    <div className={markBorder("removed", history)}>
      <MarkChip mark="removed" />
      <p
        className={cn(
          "mt-0.5 text-base leading-[1.55] text-muted-foreground line-through",
          history && HISTORY_STRIKE,
        )}
      >
        {change.before}
      </p>
    </div>
  );
}

// Removed steps with no surviving neighbour or branch have nowhere else to show.
export function DocUnanchoredRemovals() {
  const proposal = useContext(DocProposalContext);
  const branchIds = new Set(
    proposal?.nodes.flatMap((node) =>
      node.type === "conditional"
        ? node.data.branches.map((branch) => branch.id)
        : [],
    ) ?? [],
  );
  const orphans =
    proposal?.removed.filter(
      (step) =>
        !step.anchor ||
        (step.anchor.side === "branch" && !branchIds.has(step.anchor.branchId)),
    ) ?? [];
  if (!orphans.length) return null;
  return (
    <div className="mt-3 flex flex-col gap-3">
      {orphans.map((step) => (
        <RemovedStep key={step.label} step={step} />
      ))}
    </div>
  );
}

export function DocProposalBranchRemovals({
  branchId,
}: {
  branchId: string | undefined;
}) {
  const proposal = useContext(DocProposalContext);
  const removals =
    proposal?.removed.filter(
      (step) =>
        step.anchor?.side === "branch" && step.anchor.branchId === branchId,
    ) ?? [];
  if (!removals.length) return null;
  return (
    <div className="flex flex-col gap-3">
      {removals.map((step) => (
        <RemovedStep key={step.label} step={step} />
      ))}
    </div>
  );
}

export function DocProposalLoopRemovals({ loopLabel }: { loopLabel: string }) {
  const proposal = useContext(DocProposalContext);
  const removals =
    proposal?.removed.filter(
      (step) => step.anchor?.side === "loop" && step.anchor.label === loopLabel,
    ) ?? [];
  if (!removals.length) return null;
  return (
    <div className="flex flex-col gap-3">
      {removals.map((step) => (
        <RemovedStep key={step.label} step={step} />
      ))}
    </div>
  );
}

// Wraps one step of the Doc: its Added/Changed mark, removed neighbours, and removed notes.
export function DocProposalStepMark({
  node,
  children,
}: {
  node: AppNode | undefined;
  children: ReactNode;
}) {
  const proposal = useContext(DocProposalContext);
  if (!proposal || !node || !isWorkflowBlockNode(node)) return <>{children}</>;
  const label = node.data.label;
  const mark = proposal.marks.get(label);
  const notes = proposal.notes.get(label);
  const history = Boolean(proposal.history);
  const changes =
    mark === "changed" ? proposal.fieldChanges?.get(label) : undefined;
  const before = proposal.removed.filter(
    (r) => r.anchor?.label === label && r.anchor.side === "before",
  );
  const after = proposal.removed.filter(
    (r) => r.anchor?.label === label && r.anchor.side === "after",
  );
  return (
    <div className="flex flex-col gap-3">
      {before.map((step) => (
        <RemovedStep key={step.label} step={step} />
      ))}
      {notes?.above && notes.above.after === null && (
        <RemovedNote change={notes.above} />
      )}
      <div
        className={cn(
          (mark === "changed" || (history && mark === "added")) &&
            markBorder(mark, history),
        )}
      >
        {(mark === "changed" || (history && mark === "added")) && (
          <MarkChip mark={mark} />
        )}
        {children}
        {history && changes?.length ? (
          <div className="mt-3">
            <ReviewBlockChanges
              review={{
                kind: "block",
                status: "changed",
                changes,
                showStatus: true,
              }}
            />
          </div>
        ) : null}
      </div>
      {notes?.trailing && notes.trailing.after === null && (
        <RemovedNote change={notes.trailing} />
      )}
      {after.map((step) => (
        <RemovedStep key={step.label} step={step} />
      ))}
    </div>
  );
}

// Wraps one note of the Doc: added or changed notes are marked, with the old text struck through.
export function DocProposalNoteMark({
  item,
  byId,
  children,
}: {
  item: DocNoteItem;
  byId: Map<string, AppNode>;
  children: ReactNode;
}) {
  const proposal = useContext(DocProposalContext);
  const owner = byId.get(item.ownerNodeId);
  if (!proposal || !owner || !isWorkflowBlockNode(owner))
    return <>{children}</>;
  const label = owner.data.label;
  const change =
    proposal.notes.get(label)?.[
      item.placement === "above" ? "above" : "trailing"
    ];
  const kept = item.placement === "above" && proposal.keptNotes.includes(label);
  if (!change && !kept) return <>{children}</>;
  return (
    <div
      className={
        change
          ? markBorder(
              change.before === null ? "added" : "changed",
              Boolean(proposal.history),
            )
          : "border-l-2 border-border pl-3"
      }
    >
      {change ? (
        change.before === null ? (
          proposal.history && <MarkChip mark="added" />
        ) : (
          <MarkChip mark="changed" />
        )
      ) : (
        <span className="text-[11px] font-semibold text-muted-foreground">
          Kept your note
        </span>
      )}
      {children}
      {change?.before && (
        <p
          className={cn(
            "text-[13.5px] leading-[1.55] text-muted-foreground line-through",
            proposal.history && HISTORY_STRIKE,
          )}
        >
          <DocText value={change.before} />
        </p>
      )}
    </div>
  );
}
