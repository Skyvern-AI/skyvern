import { Button } from "@/components/ui/button";
import { toast } from "@/components/ui/use-toast";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { useConflictWords } from "@/routes/employees/conflictWords";
import {
  BoxActions,
  EmployeeFrame,
  EmployeeLoading,
  ResponsibilitiesBox,
} from "@/routes/employees/EmployeeFrame";
import { EmployeeHead } from "@/routes/employees/EmployeeHead";
import {
  employeeErrorMessage,
  isNotFound,
  useEmployee,
  useIsSaving,
  useStartEmployee,
} from "@/routes/employees/employeesApi";
import { RemoveEmployee } from "@/routes/employees/RemoveEmployee";
import { ResponsibilitiesConflict } from "@/routes/employees/ResponsibilitiesConflict";
import { ResponsibilitiesText } from "@/routes/employees/ResponsibilitiesText";
import type { Employee } from "@/routes/employees/types";
import { readUnsaved } from "@/routes/employees/unsavedResponsibilities";
import { useResponsibilitiesDraft } from "@/routes/employees/useResponsibilitiesDraft";
import { ReloadIcon } from "@radix-ui/react-icons";
import { type ComponentRef, useEffect, useRef, useState } from "react";
import { Navigate, useNavigate, useParams } from "react-router-dom";

export function EmployeeTrainingPage() {
  const { employeeId } = useParams();
  return <TrainingPage key={employeeId} employeeId={employeeId!} />;
}

function TrainingPage({ employeeId }: { employeeId: string }) {
  const { data, error, refetch, isSuccess } = useEmployee(employeeId);
  const saving = useIsSaving(employeeId);
  const start = useStartEmployee(employeeId);
  const [touched, setTouched] = useState(false);
  // An earlier visit may still save something. The page opens with its result.
  const [opening, setOpening] = useState<"waiting" | "retry" | "ready">(() =>
    !saving && !readUnsaved(employeeId) ? "ready" : "waiting",
  );
  useEffect(() => {
    if (opening === "waiting" && !saving) {
      void refetch().then((result) =>
        setOpening(result.isSuccess ? "ready" : "retry"),
      );
    }
  }, [opening, saving, refetch]);
  useEffect(() => {
    if (opening === "retry" && isSuccess) setOpening("ready");
  }, [opening, isSuccess]);
  const employee = opening === "ready" && !isNotFound(error) ? data : undefined;
  if (employee?.status === "archived")
    return <Navigate to="/employees" replace />;
  // Somebody who has begun to write stays here, also when a colleague has pressed "Start".
  if (
    employee &&
    employee.status !== "training" &&
    !(touched && employee.can_change) &&
    (start.isIdle || start.isError)
  ) {
    // This page would save by itself what waits in the tab. That one asks for a click.
    const waits = employee.can_change && readUnsaved(employeeId);
    return (
      <Navigate
        to={`/employees/${employeeId}${waits ? "/responsibilities" : ""}`}
        replace
      />
    );
  }
  return (
    <EmployeeFrame back="/employees" editable={employee?.can_change}>
      {employee ? (
        <div className="contents" onFocus={() => setTouched(true)}>
          <Training
            key={String(employee.can_change)}
            employee={employee}
            start={start}
          />
        </div>
      ) : (
        <EmployeeLoading
          error={opening === "waiting" ? null : error}
          onRetry={refetch}
        />
      )}
    </EmployeeFrame>
  );
}

type Props = {
  employee: Employee;
  start: ReturnType<typeof useStartEmployee>;
};

function Training({ employee, start }: Props) {
  const navigate = useNavigate();
  const draft = useResponsibilitiesDraft(employee);
  const head = useRef<ComponentRef<typeof EmployeeHead>>(null);
  const words = useConflictWords(employee);
  const isPhone = useIsBelowMd();
  const [busy, setBusy] = useState(false);
  // On a computer, the app's short message would cover "Start".
  const [chosen, setChosen] = useState<string>();
  useEffect(() => {
    if (!chosen) return;
    if (draft.theirs) return setChosen(undefined);
    const timer = window.setTimeout(() => setChosen(undefined), 5000);
    return () => window.clearTimeout(timer);
  }, [chosen, draft.theirs]);
  const editable = employee.can_change;
  const { name } = employee;
  const addedLine =
    !employee.role_id &&
    employee.responsibilities.lines.some(
      (line) =>
        line.added_by === "skyvern" &&
        draft.lines.some((item) => item.id === line.id && item.text.trim()),
    );

  async function startEmployee() {
    setBusy(true);
    try {
      const [linesSaved, headSaved] = await Promise.all([
        draft.save(),
        head.current!.save(),
      ]);
      if (linesSaved && headSaved) {
        await start.mutateAsync(undefined, {
          onSuccess: () => navigate("/employees"),
        });
        return;
      }
    } catch (error) {
      toast({
        variant: "destructive",
        title: `Couldn't start ${name}`,
        description: employeeErrorMessage(error),
      });
    }
    setBusy(false);
  }

  return (
    <>
      <EmployeeHead
        ref={head}
        employee={employee}
        editable={editable}
        readOnly={busy}
      />
      <p className="mt-4 max-w-[34rem] text-balance text-center text-[15px] leading-[22px] text-foreground max-md:max-w-none max-md:text-left">
        This is how I understand the job.
        {addedLine &&
          ` I added one line under “${editable ? "Asks you first" : "Asks first"}”.`}
      </p>
      <ResponsibilitiesBox editable={editable}>
        <div {...draft.box}>
          <ResponsibilitiesText
            name={employee.name}
            title={draft.theirs && words(draft.theirs).mine}
            other={draft.theirs?.lines}
            lines={draft.lines}
            readOnly={busy}
            onChange={editable ? draft.change : undefined}
          />
        </div>
        {!editable ? (
          <p className="border-t border-border py-3 pl-5 pr-3 text-sm text-muted-foreground [overflow-wrap:anywhere] max-md:px-4">
            Only admins and the person who trained {name} can change this.
          </p>
        ) : draft.theirs ? (
          <ResponsibilitiesConflict
            key={draft.theirs.version}
            employee={employee}
            theirs={draft.theirs}
            mine={draft.lines}
            onKeepMine={draft.keepMine}
            onTakeTheirs={draft.takeTheirs}
            onChosen={isPhone ? undefined : setChosen}
          />
        ) : (
          <BoxActions>
            {chosen && (
              <p
                role="status"
                className="mr-auto min-w-0 pl-2 text-sm leading-5 text-muted-foreground [overflow-wrap:anywhere] max-md:hidden"
              >
                {chosen}
              </p>
            )}
            <Button
              type="button"
              disabled={busy}
              onClick={startEmployee}
              className="h-auto min-h-9 max-w-full whitespace-normal py-1.5 [overflow-wrap:anywhere] max-md:min-h-11 max-md:w-full"
              aria-label={`Start ${name}`}
            >
              {busy ? (
                <ReloadIcon className="size-4 animate-spin motion-reduce:animate-none" />
              ) : (
                `Start ${name}`
              )}
            </Button>
          </BoxActions>
        )}
      </ResponsibilitiesBox>
      {editable && <RemoveEmployee employee={employee} />}
    </>
  );
}
