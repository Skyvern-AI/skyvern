import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useArchiveEmployee } from "@/routes/employees/employeesApi";
import type { Employee } from "@/routes/employees/types";
import { useState } from "react";

export function RemoveEmployee({ employee }: { employee: Employee }) {
  const [open, setOpen] = useState(false);
  const archive = useArchiveEmployee(employee);
  const { name } = employee;

  return (
    <>
      <button
        type="button"
        className="mt-[22px] max-w-full self-center rounded-sm text-sm font-medium text-muted-foreground [overflow-wrap:anywhere] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring max-md:mt-2.5 max-md:min-h-11"
        onClick={() => setOpen(true)}
      >
        Remove {name}
      </button>
      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title={`Remove ${employee.name}?`}
        description={
          employee.status === "training"
            ? undefined
            : `${name} stops right away, even in the middle of a task. What ${name} has done so far stays under “Runs”.`
        }
        contentClassName="[overflow-wrap:anywhere]"
        confirmLabel="Remove"
        isPending={archive.isPending}
        onConfirm={() => archive.mutate()}
      />
    </>
  );
}
