import { Button } from "@/components/ui/button";
import {
  BackToEmployee,
  BoxActions,
  EmployeeSkeleton,
  ReadOnlyNote,
  ResponsibilitiesBox,
} from "@/routes/employees/EmployeeFrame";
import { EmployeeHead } from "@/routes/employees/EmployeeHead";
import { EmployeeRoute } from "@/routes/employees/EmployeeRoute";
import { ResponsibilitiesText } from "@/routes/employees/ResponsibilitiesText";
import { toDraftLines } from "@/routes/employees/responsibilityLines";
import { useConflictWords } from "@/routes/employees/conflictWords";
import { useSaveResponsibilities } from "@/routes/employees/employeesApi";
import { ResponsibilitiesConflict } from "@/routes/employees/ResponsibilitiesConflict";
import type { Employee } from "@/routes/employees/types";
import { useUnsavedResponsibilities } from "@/routes/employees/useUnsavedResponsibilities";
import { ReloadIcon } from "@radix-ui/react-icons";
import { useState } from "react";

export function EmployeeResponsibilitiesPage() {
  return <EmployeeRoute Page={Responsibilities} fullScreen />;
}

type Props = { employee: Employee };

function Responsibilities({ employee }: Props) {
  const { saving } = useSaveResponsibilities(employee.employee_id);
  // An earlier visit may still save something. The page opens with its result.
  const [ready, setReady] = useState(!saving);
  if (!ready && !saving) setReady(true);
  return ready ? <Editor employee={employee} /> : <EmployeeSkeleton />;
}

function Editor({ employee }: Props) {
  const draft = useUnsavedResponsibilities(employee);
  const words = useConflictWords(employee);
  const editable = employee.can_change;
  const theirs = editable ? draft.theirs : undefined;
  return (
    <>
      <BackToEmployee employee={employee} className="max-md:hidden" />
      <EmployeeHead employee={employee} />
      <ResponsibilitiesBox editable={editable}>
        <div {...draft.box}>
          <ResponsibilitiesText
            name={employee.name}
            lines={
              editable
                ? draft.lines
                : toDraftLines(employee.responsibilities.lines)
            }
            title={theirs && words(theirs).mine}
            saved={editable ? draft.savedLines : undefined}
            other={theirs?.lines}
            onChange={editable ? draft.change : undefined}
          />
        </div>
        {theirs && (
          <ResponsibilitiesConflict
            key={theirs.version}
            employee={employee}
            theirs={theirs}
            mine={draft.lines}
            onKeepMine={draft.save}
            onTakeTheirs={draft.undo}
          />
        )}
        {editable && draft.unsaved && !theirs && (
          <BoxActions>
            <Button
              type="button"
              variant="ghost"
              className="px-3 text-muted-foreground max-md:h-11"
              disabled={draft.saving}
              onClick={draft.undo}
            >
              Undo
            </Button>
            <Button
              type="button"
              className="relative max-md:h-11 max-md:flex-1"
              disabled={draft.saving}
              onClick={draft.save}
              aria-label="Save"
            >
              <span className={draft.saving ? "invisible" : undefined}>
                Save
              </span>
              {draft.saving && (
                <ReloadIcon className="absolute size-4 animate-spin motion-reduce:animate-none" />
              )}
            </Button>
          </BoxActions>
        )}
      </ResponsibilitiesBox>
      {!editable && <ReadOnlyNote name={employee.name} />}
    </>
  );
}
