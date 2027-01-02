import { ClockIcon, CodeIcon, ListBulletIcon } from "@radix-ui/react-icons";
import { useLayoutEffect, useRef, type ReactNode } from "react";

import { GmailIcon } from "@/components/icons/GmailIcon";
import { usePageSlots, type NextStepWayProps } from "@/store/PageSlots";

import { EMBER_EVENTS } from "../emberEvents";
import type { NextStepWay } from "../nextStep";
import { useNextStepStore } from "../nextStepStore";
import type { NextStepCardData } from "../useNextStepCard";
import { AppliedCheck, EmberCard } from "./cardChrome";
import { NextStepAccountsWay } from "./NextStepAccountsWay";
import { NextStepApiWay } from "./NextStepApiWay";
import { NextStepScheduleWay } from "./NextStepScheduleWay";
import { IconLine, WayLine, WayMain, WayRow, Words } from "./nextStepParts";
import { scheduleStart } from "./nextStepSchedule";

type Props = NextStepCardData & {
  workflowPermanentId: string;
  chatId: string;
  captureEvent: (event: string, properties: Record<string, unknown>) => void;
};

type Way = {
  id: NextStepWay;
  icon: ReactNode;
  label: string;
  started: boolean;
  body: ReactNode;
};

const HEADING = "It worked. What's next?";

export function NextStepCard({
  workflowPermanentId,
  chatId,
  turnId,
  step,
  run,
  form,
  canSchedule,
  canAddEmail,
  hasSchedule,
  hasEmailTrigger,
  captureEvent,
}: Props) {
  const { nextStepEmailWay: EmailWay } = usePageSlots();
  const entry = useNextStepStore((state) => state.shown[workflowPermanentId]);
  const groupId = entry?.groupId ?? null;
  const chosen = useRef(new Set<NextStepWay>());
  const { way: named, chatRead } = step;
  const job = step.job ?? "Run it";
  function wayProps(way: NextStepWay, start: string): NextStepWayProps {
    return {
      workflowPermanentId,
      step,
      run,
      mainLabel: named === way ? `${job} ${start}` : null,
      onChosen: () => {
        if (chosen.current.has(way)) return;
        chosen.current.add(way);
        captureEvent(EMBER_EVENTS.nextStepChosen, {
          way,
          named: named === way,
        });
      },
    };
  }

  const ways: Way[] = [];
  if (canSchedule) {
    ways.push({
      id: "schedule",
      icon: <ClockIcon aria-hidden className="size-4 text-muted-foreground" />,
      label: "On a schedule",
      started: hasSchedule,
      body: (
        <NextStepScheduleWay
          {...wayProps("schedule", scheduleStart(step.cron))}
        />
      ),
    });
  }
  if (EmailWay && (canAddEmail || hasEmailTrigger)) {
    ways.push({
      id: "email",
      icon: <GmailIcon className="size-4" />,
      label: "When an email arrives",
      started: hasEmailTrigger,
      body: <EmailWay {...wayProps("email", "on each new email")} />,
    });
  }
  ways.push({
    id: "api",
    icon: <CodeIcon aria-hidden className="size-4 text-muted-foreground" />,
    label: "From your own app",
    started: false,
    body: <NextStepApiWay {...wayProps("api", "from your own app")} />,
  });
  if (form || groupId) {
    const list = form?.kind === "list";
    const start = list ? "for a whole list" : "for more accounts";
    ways.push({
      id: "batch",
      icon: (
        <ListBulletIcon aria-hidden className="size-4 text-muted-foreground" />
      ),
      label: list ? "For a whole list" : "For more accounts",
      started: !!groupId,
      body: (
        <NextStepAccountsWay
          {...wayProps("batch", start)}
          form={form}
          groupId={groupId}
          columns={entry?.columns}
        />
      ),
    });
  }

  // Record the turn before a child's query can start a background refetch.
  useLayoutEffect(() => {
    const store = useNextStepStore.getState();
    if (store.shown[workflowPermanentId]) return;
    store.remember(workflowPermanentId, { chatId, turnId });
    captureEvent(EMBER_EVENTS.nextStepShown, {
      way: named,
      named: !!named,
      chat_read: chatRead,
    });
  }, [workflowPermanentId, chatId, turnId, captureEvent, named, chatRead]);

  const main = ways.find((way) => way.id === named);
  const others = ways.filter((way) => way !== main);
  return (
    <section
      aria-label={HEADING}
      data-testid="next-step-card"
      className="min-w-0"
    >
      <EmberCard className="divide-y divide-border/55 overflow-hidden">
        <div className="flex min-w-0 flex-col gap-2.5 px-3 py-3">
          <IconLine icon={<AppliedCheck />}>
            <Words>
              <span className="font-semibold">{HEADING}</span>
            </Words>
          </IconLine>
          {main ? (
            <WayMain icon={main.icon} started={main.started}>
              {main.body}
            </WayMain>
          ) : null}
        </div>
        {main ? (
          others.length > 0 ? (
            <div className="pb-1.5 pt-2.5">
              <p className="px-3 pb-1 text-xs text-muted-foreground max-md:text-[13px]">
                Or start it
              </p>
              <ul>
                {others.map(({ id, icon, label, started, body }) => (
                  <WayLine key={id} icon={icon} label={label} started={started}>
                    {body}
                  </WayLine>
                ))}
              </ul>
            </div>
          ) : null
        ) : (
          <ul className="divide-y divide-border/55">
            {ways.map(({ id, icon, label, started, body }) => (
              <li key={id}>
                <WayRow
                  icon={icon}
                  title={`${job} ${label.toLowerCase()}`}
                  started={started}
                >
                  {body}
                </WayRow>
              </li>
            ))}
          </ul>
        )}
      </EmberCard>
    </section>
  );
}
