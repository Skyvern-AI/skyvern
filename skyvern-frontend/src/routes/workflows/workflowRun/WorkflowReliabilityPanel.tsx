import { WorkflowFindingsButton } from "@/components/WorkflowFindingsSlot";
import { useWorkflowReliabilityQuery } from "../hooks/useWorkflowReliabilityQuery";
import {
  reliabilityHasActivity,
  reliabilityLabel,
  reliabilityShowsState,
  reliabilityTone,
} from "./reliabilityStatus";

type Props = {
  workflowPermanentId?: string;
};

function formatRate(healRate: number): string {
  return `${Math.round(healRate * 100)}%`;
}

function WorkflowReliabilityPanel({ workflowPermanentId }: Props) {
  const { data: reliability } = useWorkflowReliabilityQuery({
    workflowPermanentId,
  });
  // "list" on purpose: this is the Agents list row's control, which draws the one "Needs a look" pill for both
  // reliability and open findings.
  const attention = workflowPermanentId ? (
    <WorkflowFindingsButton
      workflowPermanentId={workflowPermanentId}
      surface="list"
      reliability={reliability}
    />
  ) : null;

  if (!reliability || !reliabilityHasActivity(reliability)) {
    return attention;
  }

  const showsState = reliabilityShowsState(reliability);
  const healed = reliability.healed_runs > 0;
  const baseStory = healed
    ? `Self-healed in ${reliability.healed_runs} of the last ${reliability.window_runs} runs`
    : `Fell back to a backup on ${reliability.floor_runs} of the last ${reliability.window_runs} runs`;
  const streakStory =
    healed && reliability.consecutive_healed_runs > 1
      ? ` - ${reliability.consecutive_healed_runs} in a row`
      : "";
  const rateStory = healed
    ? ` - ${formatRate(reliability.heal_rate)} rate`
    : "";

  if (!showsState) {
    return (
      <section>
        <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
          Reliability
        </p>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          {attention}
          <p className="text-sm text-muted-foreground">
            {baseStory} - not enough runs to assess yet.
          </p>
        </div>
      </section>
    );
  }

  const isAmber = reliabilityTone(reliability.state) === "amber";

  return (
    <section>
      <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
        Reliability
      </p>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        {reliability.state === "watch" ? (
          <span className="inline-flex items-center rounded border border-border bg-warning/15 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-warning">
            {reliabilityLabel(reliability.state)}
          </span>
        ) : null}
        {attention}
        <p
          className={
            isAmber ? "text-sm text-warning" : "text-sm text-muted-foreground"
          }
        >
          {baseStory}
          {streakStory}
          {rateStory}
        </p>
      </div>
    </section>
  );
}

export { WorkflowReliabilityPanel };
