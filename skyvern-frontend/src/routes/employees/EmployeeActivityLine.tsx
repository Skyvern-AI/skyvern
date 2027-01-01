import { MoonIcon } from "@/components/icons/MoonIcon";
import { compactTimeFormat, parseServerDate } from "@/util/timeFormat";
import type { EmployeeActivity } from "./types";

type Props = {
  activity: EmployeeActivity;
};

export function EmployeeActivityLine({ activity }: Props) {
  let text: string;
  let sign;
  switch (activity.state) {
    case "training":
      text = "In training";
      break;
    case "working":
      text = activity.text || "Working";
      sign = (
        <span className="size-[7px] shrink-0 rounded-full bg-green-600 shadow-[0_0_0_3px_rgba(22,163,74,0.15)]" />
      );
      break;
    case "waiting":
      text = "Waiting for you";
      sign = (
        <span className="size-[7px] shrink-0 rounded-full bg-orange-500 shadow-[0_0_0_3px_rgba(249,115,22,0.15)]" />
      );
      break;
    case "asleep": {
      const until = parseServerDate(activity.until);
      text = until
        ? `Asleep until ${compactTimeFormat.format(until)}`
        : "Asleep";
      sign = (
        <MoonIcon className="size-[13px] shrink-0 text-muted-foreground" />
      );
      break;
    }
    case "paused":
      text = "Paused";
      sign = (
        <span className="size-[7px] shrink-0 rounded-full bg-neutral-400 shadow-[0_0_0_3px_rgba(163,163,163,0.18)]" />
      );
      break;
  }
  return (
    <div className="flex min-w-0 items-center gap-2 pl-0.5 text-[13px] leading-[19px] text-foreground">
      {sign}
      <span className="truncate tabular-nums">{text}</span>
    </div>
  );
}
