import type { WorkflowReliability } from "@/routes/workflows/types/reliabilityTypes";
import { WorkflowReliabilityBadge } from "@/routes/workflows/WorkflowReliabilityBadge";
import type { ReactNode } from "react";
import { usePageSlots } from "@/store/PageSlots";

function WorkflowFindingsBoundary({
  workflowPermanentIds,
  children,
}: Readonly<{ workflowPermanentIds: readonly string[]; children: ReactNode }>) {
  const { workflowFindingsScope: Scope } = usePageSlots();
  return Scope ? (
    <Scope workflowPermanentIds={workflowPermanentIds}>{children}</Scope>
  ) : (
    <>{children}</>
  );
}

function WorkflowFindingsButton(
  props: Readonly<{
    workflowPermanentId: string;
    title?: string;
    surface: "list" | "editor";
    placement?: "header";
    reliability?: WorkflowReliability;
    open?: boolean;
    onOpenChange?: (open: boolean) => void;
    returnFocus?: () => void;
  }>,
) {
  const { workflowFindingsTrigger: Trigger } = usePageSlots();
  if (Trigger) return <Trigger {...props} />;
  // Without the findings slot, the reliability badge stays in the Reliability row, not the page header.
  return props.placement === "header" ? null : (
    <WorkflowReliabilityBadge reliability={props.reliability} />
  );
}

function WorkflowFindingsMenuItem(
  props: Readonly<{
    workflowPermanentId: string;
    onSelect: () => void;
    className?: string;
  }>,
) {
  const { workflowFindingsMenuItem: Item } = usePageSlots();
  return Item ? <Item {...props} /> : null;
}

export {
  WorkflowFindingsBoundary,
  WorkflowFindingsButton,
  WorkflowFindingsMenuItem,
};
