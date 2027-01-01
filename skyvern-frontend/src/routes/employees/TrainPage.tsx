import { useRef, useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowUpIcon, LockClosedIcon, ReloadIcon } from "@radix-ui/react-icons";
import promptBoxBg from "@/assets/promptBoxBg.png";
import { AutoResizingTextarea } from "@/components/AutoResizingTextarea/AutoResizingTextarea";
import { SpeechInputButton } from "@/components/SpeechInputButton";
import { Skeleton } from "@/components/ui/skeleton";
import { toast } from "@/components/ui/use-toast";
import { useSpeechToTextField } from "@/hooks/useSpeechToTextField";
import {
  employeeErrorMessage,
  useEmployees,
  useEmployeesAccess,
  useTrainEmployee,
} from "./employeesApi";
import { personForNewEmployee } from "./portraits";
import { RoleGallery } from "./RoleGallery";
import type { Employee, TrainRequest } from "./types";

export function TrainPage() {
  const { data } = useEmployees();
  const { ready, canTrain } = useEmployeesAccess();

  if (!data || !ready) {
    return (
      <div className="relative isolate flex flex-col items-center pb-4 pt-2 md:pt-24">
        <div className="flex w-full max-w-[45rem] flex-col items-start md:items-center">
          <Skeleton className="h-8 w-60 md:h-[38px] md:w-72" />
          <Skeleton className="mt-2.5 h-[66px] w-full md:h-[22px]" />
          <Skeleton className="mt-6 h-40 w-full rounded-2xl md:mt-9 md:h-[152px]" />
        </div>
      </div>
    );
  }

  if (!canTrain) {
    return (
      <div className="mt-8 flex items-center gap-3 rounded-lg border border-border bg-slate-elevation1 px-5 py-4 text-sm">
        <LockClosedIcon className="size-4 shrink-0" />
        Your role can view employees but not train them. Ask an admin to train
        one.
      </div>
    );
  }

  return <TrainForm employees={data.employees} />;
}

function TrainForm({ employees }: { employees: Employee[] }) {
  const navigate = useNavigate();
  const create = useTrainEmployee();
  const createInFlight = useRef(false);
  const busy = create.isPending || create.isSuccess;
  const busyRoleId = busy ? (create.variables.role_id ?? null) : null;
  const [prompt, setPrompt] = useState("");
  const speech = useSpeechToTextField({
    value: prompt,
    onChange: setPrompt,
    enabled: !busy,
  });

  function train(
    request: Pick<TrainRequest, "description" | "lines" | "role_id" | "title">,
  ) {
    if (createInFlight.current) return;
    createInFlight.current = true;
    speech.cancel();
    const person = personForNewEmployee(employees);
    create.mutate(
      {
        ...request,
        name: person.name,
        picture_key: person.key,
        time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      },
      {
        onSuccess: (employee) => {
          navigate(`/employees/train/${employee.employee_id}`);
        },
        onError: (error) => {
          createInFlight.current = false;
          toast({
            variant: "destructive",
            title: "Couldn't create the employee",
            description: employeeErrorMessage(error),
          });
        },
      },
    );
  }

  const handlePromptKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    // With no precise pointer (a phone) assume an on-screen keyboard, which has no Shift+Enter, so Return stays a
    // newline and the send button submits. A tablet with a keyboard but no trackpad falls in this bucket too.
    if (
      e.key !== "Enter" ||
      e.shiftKey ||
      e.nativeEvent.isComposing ||
      !window.matchMedia?.("(any-pointer: fine)").matches
    ) {
      return;
    }
    e.preventDefault();
    if (prompt.trim()) {
      train({ description: prompt.trim() });
    }
  };

  return (
    <div className="space-y-10">
      <div className="relative isolate flex flex-col items-center pb-4 pt-2 md:pt-24">
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 top-0 -z-10 h-[30rem] opacity-85 invert [mask-image:radial-gradient(closest-side,#000_35%,transparent_100%)] dark:opacity-100 dark:invert-0 md:h-[35rem]"
          style={{ background: `url(${promptBoxBg}) 50% / cover no-repeat` }}
        />
        <div className="flex w-full max-w-[45rem] flex-col items-start text-left md:items-center md:text-center">
          <h1 className="text-2xl font-semibold tracking-tight md:text-[1.875rem] md:leading-[2.375rem]">
            Train an AI employee
          </h1>
          <p className="mt-2.5 text-[15px] leading-[22px] text-muted-foreground">
            Explain the job like you would to a new coworker. They work on their
            own and ask when they need you.
          </p>
        </div>
        <div className="mt-6 flex w-full max-w-[45rem] flex-col md:mt-9">
          <div className="flex w-full flex-col rounded-2xl border border-input bg-background text-muted-foreground shadow-[0_12px_32px_rgba(0,0,0,0.06)] transition-[border-color,box-shadow] focus-within:border-foreground/20 focus-within:shadow-[0_0_0_4px_rgba(79,70,229,0.10),0_12px_32px_rgba(0,0,0,0.06)] dark:bg-slate-elevation1 dark:shadow-[0_12px_32px_rgba(0,0,0,0.35)] dark:focus-within:shadow-[0_0_0_4px_rgba(165,180,252,0.14),0_12px_32px_rgba(0,0,0,0.35)]">
            <AutoResizingTextarea
              aria-label="Explain the job"
              placeholder="Answer customers who ask where their order is. Show me each answer before it goes out."
              className="max-h-[14rem] min-h-[6rem] resize-none overflow-y-auto border-0 bg-transparent px-5 pb-1.5 pt-[18px] text-base leading-6 text-foreground shadow-none placeholder:text-muted-foreground hover:border-0 focus-visible:ring-0 md:text-[15px]"
              value={prompt}
              readOnly={busy}
              onChange={(e) => setPrompt(e.target.value)}
              onKeyDown={handlePromptKeyDown}
            />
            <div className="flex items-center gap-1.5 px-2.5 pb-2.5 pt-2">
              <SpeechInputButton
                isSupported={speech.isSupported}
                isListening={speech.isListening}
                isHearingSpeech={speech.isHearingSpeech}
                disabled={busy}
                onToggle={speech.toggle}
                className="size-11 rounded-full border-0 bg-transparent md:size-9"
                iconClassName="h-[18px] w-[18px]"
              />
              <button
                type="button"
                aria-label="Send"
                disabled={!prompt.trim() || busy}
                className="ml-auto flex size-11 shrink-0 items-center justify-center rounded-lg bg-cta text-cta-foreground transition hover:bg-cta-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring active:scale-[0.92] disabled:pointer-events-none disabled:opacity-50 md:size-9"
                onClick={() => train({ description: prompt.trim() })}
              >
                {busy && busyRoleId === null ? (
                  <ReloadIcon
                    aria-hidden="true"
                    className="size-4 animate-spin motion-reduce:animate-none"
                  />
                ) : (
                  <ArrowUpIcon aria-hidden="true" className="size-4" />
                )}
              </button>
            </div>
          </div>
        </div>
      </div>
      <RoleGallery
        busy={busy}
        busyRoleId={busyRoleId}
        onUse={(role) =>
          train({ lines: role.lines, role_id: role.id, title: role.name })
        }
      />
    </div>
  );
}
