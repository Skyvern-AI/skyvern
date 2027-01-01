import {
  cronToHumanReadable,
  getLocalTimezone,
  isValidCron,
  meetsMinCronInterval,
} from "../../editor/panels/schedulePanel/cronUtils";
import {
  cronToScheduleBuilder,
  DAY_OF_WEEK_OPTIONS,
  to12Hour,
} from "../../editor/panels/schedulePanel/scheduleBuilder";
import { getCadenceNextRuns } from "../../editor/panels/schedulePanel/scheduleCadence";
import type { WorkflowSchedule } from "../../types/scheduleTypes";
import { knownTimezone } from "../nextStep";
import { joinWords } from "./nextStepInputs";

export function canStillRun(schedule: WorkflowSchedule): boolean {
  return !schedule.run_at || schedule.dispatch_status === "pending";
}

export function usableCron(cron: string | null): cron is string {
  return !!cron?.trim() && isValidCron(cron) && meetsMinCronInterval(cron);
}

function weekdays(days: number[]): boolean {
  return days.join(",") === "1,2,3,4,5";
}

export function scheduleStart(cron: string | null): string {
  const builder = usableCron(cron) ? cronToScheduleBuilder(cron) : null;
  switch (builder?.frequency) {
    case "hourly":
      return "every hour";
    case "daily":
      return "every day";
    case "weekly":
      return weekdays(builder.daysOfWeek) ? "every weekday" : "every week";
    case "monthly":
      return "every month";
    default:
      return "on a schedule";
  }
}

function ordinal(day: number): string {
  if (day >= 11 && day <= 13) return `${day}th`;
  const suffix = ["th", "st", "nd", "rd"][day % 10] ?? "th";
  return `${day}${suffix}`;
}

function dayNames(days: number[]): string {
  if (weekdays(days)) return "weekday";
  return joinWords(
    DAY_OF_WEEK_OPTIONS.filter(({ value }) => days.includes(value)).map(
      ({ label }) => label,
    ),
  );
}

function rhythm(cron: string): string {
  const builder = cronToScheduleBuilder(cron);
  if (!builder) return cronToHumanReadable(cron).replace(/\.$/, "");
  const { frequency, minute, hour, daysOfWeek, dayOfMonth } = builder;
  const { hour12, meridiem } = to12Hour(hour);
  const time = `${hour12}:${String(minute).padStart(2, "0")} ${meridiem}`;
  switch (frequency) {
    case "hourly":
      return minute === 0
        ? "Every hour"
        : `Every hour, at ${minute} minute${minute === 1 ? "" : "s"} past`;
    case "daily":
      return `Every day at ${time}`;
    case "weekly":
      return `Every ${dayNames(daysOfWeek)} at ${time}`;
    case "monthly":
      return `On the ${ordinal(dayOfMonth)} at ${time}`;
  }
}

function zoneSuffix(timezone: string): string {
  return timezone === getLocalTimezone() ? "" : ` (${timezone})`;
}

export function scheduleSentence(
  cron: string,
  timezone: string,
  showZone = false,
): string {
  const zone = showZone ? ` (${timezone})` : zoneSuffix(timezone);
  return `${rhythm(cron)}${zone}.`;
}

export function nextRun(schedules: ReadonlyArray<WorkflowSchedule>) {
  let next: { date: Date; schedule: WorkflowSchedule } | undefined;
  for (const schedule of schedules) {
    if (!schedule.enabled) continue;
    const [date] = knownTimezone(schedule.timezone)
      ? getCadenceNextRuns(schedule, schedule.timezone, 1)
      : [];
    // Without a date for this one, no other one is surely the next.
    if (!date) return null;
    if (!next || date < next.date) next = { date, schedule };
  }
  if (!next) return null;
  const { date, schedule } = next;
  const timeZone = schedule.timezone;
  const day = date.toLocaleDateString("en-US", {
    timeZone,
    month: "long",
    day: "numeric",
  });
  const time = date.toLocaleTimeString("en-US", {
    timeZone,
    hour: "numeric",
    minute: "2-digit",
  });
  return { schedule, time: `${day}, ${time}`, zone: zoneSuffix(timeZone) };
}
