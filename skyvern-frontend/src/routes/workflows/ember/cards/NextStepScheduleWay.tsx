import { useMutation } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import type { NextStepWayProps } from "@/store/PageSlots";
import { cn } from "@/util/utils";

import { ScheduleConfigFields } from "../../components/ScheduleConfigFields";
import { getLocalTimezone } from "../../editor/panels/schedulePanel/cronUtils";
import { useCreateScheduleMutation } from "../../hooks/useScheduleMutations";
import { useWorkflowSchedulesQuery } from "../../hooks/useWorkflowSchedulesQuery";
import type {
  CreateScheduleRequest,
  WorkflowSchedule,
} from "../../types/scheduleTypes";
import { joinWords, repeatedInputs, testedInputs } from "./nextStepInputs";
import { NextStepInTriggers } from "./NextStepInTriggers";
import {
  Act,
  Aside,
  BesideIcon,
  Buttons,
  Change,
  Checked,
  Explains,
  InlineLink,
  Press,
  Rest,
  Say,
  Statement,
} from "./nextStepParts";
import { NextStepStart } from "./NextStepRefusal";
import {
  canStillRun,
  nextRun,
  scheduleSentence,
  usableCron,
} from "./nextStepSchedule";
import { isClientError } from "./runGroup";

const CHOICES = [
  { label: "Every day", cron: "0 9 * * *" },
  { label: "Every week", cron: "0 9 * * 1" },
  { label: "Every month", cron: "0 9 1 * *" },
];

// The shared pickers are laid out for a page. The card has room for about 170 px beside the icon.
const NARROW_PICKERS = cn(
  "min-w-0 pt-0.5 [&>div]:space-y-3.5",
  "[&_button[role=combobox]]:min-w-0 [&_button[role=combobox]]:bg-transparent",
  "[&_button[role=combobox]]:px-2.5",
  "[&_div.items-center]:gap-1.5 [&_div.items-center>button]:pl-2",
  "[&_div.items-center>button]:pr-0.5",
  "max-md:[&_.text-xs]:text-[13px] max-md:[&_button]:min-h-10",
  "max-md:[&_button]:min-w-10",
);

export function NextStepScheduleWay(props: NextStepWayProps) {
  const { step, run, mainLabel, onChosen, workflowPermanentId } = props;
  const { data: schedules, refetch } = useWorkflowSchedulesQuery();
  const create = useCreateScheduleMutation({ quiet: true });
  const [choosing, setChoosing] = useState(!mainLabel);
  const [cron, setCron] = useState<string | null>(null);
  const [timezone, setTimezone] = useState(
    () => step.timezone ?? getLocalTimezone(),
  );
  const [editing, setEditing] = useState(false);
  const start = useMutation({
    // A second press, even after a remount, waits for the first schedule.
    scope: { id: `next-step-schedule-${workflowPermanentId}` },
    mutationFn: async (request: CreateScheduleRequest) => {
      const { data } = await refetch({ throwOnError: true });
      if (!data?.some(canStillRun)) await create.mutateAsync(request);
    },
    onError: (error) => {
      if (!isClientError(error)) setEditing(false);
    },
  });

  // After a lost answer the schedule may stand already, so "Change" first reads whether it does.
  const look = useMutation({
    mutationFn: () => refetch({ throwOnError: true }),
    onSuccess: () => {
      start.reset();
      setEditing(true);
    },
  });

  // The plan's limit takes the button away. An upgrade or a removed schedule in another tab can lift it.
  const refused = start.isError && isClientError(start.error);
  const { reset } = start;
  useEffect(() => {
    if (!refused) return;
    const askAgain = () => {
      if (!document.hidden) reset();
    };
    window.addEventListener("focus", askAgain);
    document.addEventListener("visibilitychange", askAgain);
    return () => {
      window.removeEventListener("focus", askAgain);
      document.removeEventListener("visibilitychange", askAgain);
    };
  }, [refused, reset]);

  // The server lists a schedule before it registers it, and takes it back when that fails. So after a lost answer
  // only the next press settles it.
  const lost = start.isError && !refused;
  const unclear = start.isPending || lost;
  const live = schedules?.filter(canStillRun);
  if (!unclear && live?.length) {
    return <ScheduleDone schedules={live} brings={step.brings} />;
  }

  const inputs = testedInputs(run);
  if (inputs.missing.length) {
    return <NextStepInTriggers {...props} missing={inputs.missing} />;
  }

  if (cron === null) {
    if (!choosing) {
      return (
        <Act
          onClick={() => {
            onChosen();
            if (usableCron(step.cron)) setCron(step.cron);
            else setChoosing(true);
          }}
        >
          {mainLabel}
        </Act>
      );
    }
    return (
      <Rest>
        <Explains>
          The agent runs by itself at the time that you choose.
        </Explains>
        <Buttons data-form>
          {CHOICES.map((choice) => (
            <Press
              key={choice.cron}
              variant="outline"
              onClick={() => {
                if (!mainLabel) onChosen();
                setCron(choice.cron);
              }}
            >
              {choice.label}
            </Press>
          ))}
        </Buttons>
      </Rest>
    );
  }

  const repeated = repeatedInputs(inputs);
  const note = repeated.length
    ? `Uses ${joinWords(repeated)} each time.`
    : null;
  // The person named a schedule that the card can't take over, maybe in a zone that this browser doesn't know.
  const showZone = !!mainLabel && !usableCron(step.cron);
  return (
    <>
      {editing ? (
        <BesideIcon>
          <div data-form className={NARROW_PICKERS}>
            <ScheduleConfigFields
              pickersOnly
              size="compact"
              cronExpression={cron}
              timezone={timezone}
              onCronChange={setCron}
              onTimezoneChange={setTimezone}
              disabled={start.isPending}
            />
          </div>
          {note ? <Aside>{note}</Aside> : null}
        </BesideIcon>
      ) : (
        <Say
          note={note}
          change={
            <Change onClick={() => (lost ? look.mutate() : setEditing(true))} />
          }
        >
          {scheduleSentence(cron, timezone, showZone)}
        </Say>
      )}
      <NextStepStart
        error={start.error}
        again={
          <>
            Check{" "}
            <InlineLink newTab to="/schedules">
              Schedules
            </InlineLink>{" "}
            before you press again.
          </>
        }
      >
        <Act
          busy={start.isPending || look.isPending}
          onClick={() =>
            start.mutate({
              cron_expression: cron,
              timezone,
              enabled: true,
              parameters: inputs.payload,
            })
          }
        >
          Start the schedule
        </Act>
      </NextStepStart>
    </>
  );
}

function ScheduleDone({
  schedules,
  brings,
}: Readonly<{
  schedules: ReadonlyArray<WorkflowSchedule>;
  brings: string | null;
}>) {
  const enabled = schedules.find((schedule) => schedule.enabled);
  const next = nextRun(schedules);
  const { workflow_permanent_id, workflow_schedule_id } =
    next?.schedule ?? enabled ?? schedules[0]!;
  const note = brings
    ? `Each new ${brings} is saved in its run.`
    : "Each result is saved in its run.";
  return (
    <Checked>
      <Statement
        note={enabled ? note : null}
        change={
          <Change
            to={`/schedules/${workflow_permanent_id}/${workflow_schedule_id}`}
          />
        }
      >
        <span className="font-semibold">
          {enabled ? "Scheduled." : "Schedule switched off."}
        </span>
        {next ? (
          <>
            {" "}
            Next run: <span className="whitespace-nowrap">{next.time}</span>
            {next.zone}.
          </>
        ) : null}
      </Statement>
    </Checked>
  );
}
