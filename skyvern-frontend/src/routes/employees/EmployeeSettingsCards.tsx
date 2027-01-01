import { Label } from "@/components/ui/label";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import {
  showEmployeeError,
  useUpdateEmployee,
} from "@/routes/employees/employeesApi";
import type { Employee } from "@/routes/employees/types";
import { cn } from "@/util/utils";

type Props = { employee: Employee };

export function SignatureCard({ employee }: Props) {
  const { name } = employee;
  const update = useUpdateEmployee(employee.employee_id);
  const pending = update.isPending ? update.variables : undefined;
  const selected = pending?.signature_says_ai ?? employee.signature_says_ai;
  const heading = `How ${name} signs an email`;

  function choice(saysAI: boolean) {
    const label = saysAI
      ? `Say that ${name} is an AI`
      : "Only the name and company";
    const preview = (
      <span className="mt-3 block rounded-lg bg-slate-elevation1 px-3.5 pb-3 pt-3 text-sm font-normal leading-[21px] dark:bg-slate-elevation2">
        <span className="text-muted-foreground">
          Thanks, and have a great day!
        </span>
        <span className="mt-3.5 block font-semibold">{employee.name}</span>
        <span className="block text-muted-foreground">
          {saysAI && "AI employee, "}
          {employee.company_name}
        </span>
      </span>
    );
    if (!employee.can_change) {
      return (
        <div className="mt-3.5 text-sm font-medium">
          {label}
          {preview}
        </div>
      );
    }
    return (
      <Label
        className={cn(
          "min-w-0 cursor-pointer rounded-xl border border-input px-4 pb-4 pt-3.5 leading-5",
          selected === saysAI && "border-foreground ring-1 ring-foreground",
        )}
      >
        <span className="flex items-center gap-[9px]">
          <RadioGroupItem
            value={String(saysAI)}
            aria-label={label}
            className="shrink-0"
          />
          {label}
        </span>
        {preview}
      </Label>
    );
  }

  return (
    <section className="rounded-2xl border border-input bg-background px-5 py-[18px] [overflow-wrap:anywhere] dark:bg-slate-elevation1">
      <h2 className="text-[15px] font-semibold leading-[22px]">{heading}</h2>
      {employee.can_change ? (
        <RadioGroup
          aria-label={heading}
          className="mt-3.5 gap-3 md:grid-cols-2"
          value={String(selected)}
          onValueChange={(value) =>
            void update
              .mutateAsync({ signature_says_ai: value === "true" })
              .catch(showEmployeeError)
          }
        >
          {choice(true)}
          {choice(false)}
        </RadioGroup>
      ) : (
        choice(selected)
      )}
    </section>
  );
}
