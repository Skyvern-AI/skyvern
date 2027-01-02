import { ToastAction } from "@/components/ui/toast";
import { toast } from "@/components/ui/use-toast";
import { useUser } from "@/hooks/useUser";
import { type Employee, type Responsibilities } from "@/routes/employees/types";
import { useWorkflowCreatorDirectory } from "@/store/WorkflowCreatorContext";
import { compactTimeFormat, parseServerDate } from "@/util/timeFormat";
import { Link } from "react-router-dom";

const dayFormat = new Intl.DateTimeFormat(undefined, {
  month: "long",
  day: "numeric",
});

// What both pages say when two people have changed the same text.
export function useConflictWords(employee: Employee) {
  const { resolveMemberName } = useWorkflowCreatorDirectory();
  const userId = useUser().get()?.id;
  const { name } = employee;
  const itself: Record<string, string> = { employee: name, skyvern: "Skyvern" };

  return ({ saved_by, created_at }: Responsibilities) => {
    const date = parseServerDate(created_at) ?? new Date();
    const isToday = date.toDateString() === new Date().toDateString();
    const day = isToday ? "" : `on ${dayFormat.format(date)} `;
    const clock = compactTimeFormat.format(date).replace(/\s/g, "\u00a0");
    const time = `${day}at ${clock}`;
    const dot = time.endsWith(".") ? "" : ".";
    const later = {
      title: `Your changes to ${name}'s responsibilities aren't saved yet`,
      choose: "Choose which one to keep.",
    };

    if (saved_by === userId) {
      const changed = `You changed ${name}'s responsibilities ${time} in another window`;
      return {
        mine: "This text",
        theirs: "The other text",
        changed: `${changed}.`,
        unsaved: "The text above isn't saved until you choose.",
        warning: "If you keep this text, the other changes will be gone.",
        take: "Use the other text",
        keep: "Keep this text",
        taken: "You're using the other text now",
        below: {
          title: changed,
          description:
            "This text isn't saved until you choose. Scroll down to see the other text.",
        },
        later: {
          title: later.title,
          description: `You changed the same text ${time} in another window. ${later.choose}`,
        },
      };
    }

    const person =
      itself[saved_by] ?? resolveMemberName(saved_by)?.split(" ", 1)[0];
    const who = person || "Somebody else";
    const whose = person ? `${who}'s` : "their";
    const changed = `${who} changed ${name}'s responsibilities ${time}`;
    return {
      mine: "Your text",
      theirs: person ? `${whose} text` : "Their text",
      changed: `${changed}${isToday ? ", while you were writing." : dot}`,
      unsaved: "Your text above isn't saved until you choose.",
      warning: `If you keep your text, ${whose} changes will be gone.`,
      take: `Use ${whose} text`,
      keep: "Keep my text",
      taken: `You're using ${whose} text now`,
      below: {
        title: changed,
        description: `Your text isn't saved until you choose. Scroll down to see ${whose} text.`,
      },
      later: {
        title: later.title,
        description: `${who} changed the same text ${time}${dot} ${later.choose}`,
      },
    };
  };
}

// For a refusal that comes after somebody has left the page.
export function useAskLater(employee: Employee) {
  const words = useConflictWords(employee);
  const open = `Open ${employee.name}`;
  // This address leads somebody in training on to the training.
  const page = `/employees/${employee.employee_id}/responsibilities`;
  return (theirs: Responsibilities) => {
    toast({
      ...words(theirs).later,
      duration: 15_000,
      className: "[overflow-wrap:anywhere]",
      action: (
        <ToastAction altText={open} asChild className="max-md:h-11">
          <Link to={page}>{open}</Link>
        </ToastAction>
      ),
    });
  };
}
