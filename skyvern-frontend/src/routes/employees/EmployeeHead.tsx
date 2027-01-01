import { toast } from "@/components/ui/use-toast";
import {
  employeeErrorMessage,
  type EmployeePatch,
  useEmployees,
  useUpdateEmployee,
} from "@/routes/employees/employeesApi";
import { GrowingField } from "@/routes/employees/GrowingField";
import { Portrait } from "@/routes/employees/Portrait";
import { nextPerson, PEOPLE } from "@/routes/employees/portraits";
import { type Employee, oneLine } from "@/routes/employees/types";
import { ReloadIcon } from "@radix-ui/react-icons";
import {
  forwardRef,
  type ChangeEvent,
  type KeyboardEvent,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from "react";

type Props = { employee: Employee; editable?: boolean; readOnly?: boolean };
type Handle = { save: () => Promise<boolean> };

function useLocalValue<T>() {
  const [value, setValue] = useState<T>();
  const current = useRef<T>();
  function set(next?: T) {
    current.current = next;
    setValue(next);
  }
  return { value, get: () => current.current, set };
}

function useHeadField(shown: string, onLeave: () => void) {
  // Stands while the cursor is in the field, so no answer replaces the words there.
  const draft = useLocalValue<{ text: string; changed: boolean }>();
  return {
    take() {
      const edit = draft.get();
      if (!edit?.changed) return;
      draft.set({ ...edit, changed: false });
      return oneLine(edit.text);
    },
    input: {
      value: draft.value?.text ?? shown,
      onFocus() {
        if (!draft.get()) draft.set({ text: shown, changed: false });
      },
      onChange(event: ChangeEvent<HTMLTextAreaElement>) {
        const input = event.currentTarget;
        if (input.value.includes("\n")) {
          const { selectionStart, selectionEnd } = input;
          input.value = input.value.replace(/\n/g, " ");
          input.setSelectionRange(selectionStart, selectionEnd);
        }
        draft.set({ text: input.value, changed: true });
      },
      onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
        if (event.nativeEvent.isComposing) return;
        if (event.key === "Escape") draft.set({ text: "", changed: true });
        if (event.key === "Enter" || event.key === "Escape") {
          event.preventDefault();
          event.currentTarget.blur();
        }
      },
      onBlur() {
        onLeave();
        draft.set();
      },
    },
  };
}

export const EmployeeHead = forwardRef<Handle, Props>(function EmployeeHead(
  { employee, editable, readOnly },
  ref,
) {
  const { employee_id: id } = employee;
  const { data } = useEmployees();
  const { mutateAsync } = useUpdateEmployee(id);
  // What the screen shows and no answer has confirmed. Each request has all of it.
  const unsaved = useLocalValue<EmployeePatch>();
  const failed = useRef(false);
  const last = useRef<Promise<boolean>>();
  const shown = { ...employee, ...unsaved.value };

  function save(more?: (now: Employee) => EmployeePatch) {
    const now = { ...employee, ...unsaved.get() };
    // An emptied field goes back to the last words that haven't failed.
    const before = failed.current ? employee : now;
    const typedName = name.take();
    const typedRole = role.take();
    const patch: EmployeePatch = {};
    if (typedName !== undefined) patch.name = typedName || before.name;
    if (typedRole !== undefined) patch.title = typedRole || before.title;
    if (patch.name === now.name) delete patch.name;
    if (patch.title === now.title) delete patch.title;
    Object.assign(patch, more?.({ ...now, ...patch }));
    if (!Object.keys(patch).length && !failed.current) return;
    const sent = { ...unsaved.get(), ...patch };
    unsaved.set(sent);
    failed.current = false;
    last.current = mutateAsync(sent).then(
      () => {
        if (unsaved.get() === sent) unsaved.set();
        return true;
      },
      (error: unknown) => {
        if (unsaved.get() === sent) {
          failed.current = true;
          toast({
            variant: "destructive",
            title: "Couldn't save your changes",
            description: employeeErrorMessage(error),
          });
        }
        return false;
      },
    );
  }

  const name = useHeadField(shown.name, save);
  const role = useHeadField(shown.title, save);

  const newestSave = useRef(save);
  newestSave.current = save;
  useEffect(() => () => newestSave.current(), []);

  useImperativeHandle(ref, () => ({
    async save() {
      newestSave.current();
      return last.current ?? true;
    },
  }));

  function changePicture() {
    if (!data) return;
    const others = data.employees.filter((other) => other.employee_id !== id);
    save((now) => {
      const next = nextPerson(now.picture_key, others);
      const person = PEOPLE.find(({ key }) => key === now.picture_key);
      return {
        picture_key: next.key,
        ...(person?.name === now.name && { name: next.name }),
      };
    });
  }

  const nameClass =
    "text-center text-[1.875rem] font-semibold leading-[2.375rem] tracking-tight max-md:text-left max-md:text-2xl max-md:leading-8";
  const roleClass =
    "text-center text-[15px] leading-[22px] text-muted-foreground max-md:text-left max-md:text-base max-md:leading-6";

  return (
    <div className="flex w-full max-w-[45rem] flex-col items-center text-center max-md:flex-row max-md:gap-4 max-md:text-left">
      <div className="relative shrink-0">
        <Portrait
          pictureKey={shown.picture_key}
          name={name.input.value}
          className="size-[88px] max-md:size-[72px]"
        />
        {editable && (
          <button
            type="button"
            aria-label="Make another picture"
            disabled={!data || readOnly}
            onClick={changePicture}
            className="absolute -bottom-0.5 -right-0.5 flex size-7 items-center justify-center rounded-full border border-neutral-200 bg-white text-neutral-600 shadow-[0_1px_3px_rgba(0,0,0,0.12)] dark:border-neutral-700 dark:bg-neutral-800 dark:text-neutral-300 max-md:size-6 max-md:after:absolute max-md:after:-inset-2.5"
          >
            <ReloadIcon className="size-3.5 max-md:size-3" />
          </button>
        )}
      </div>
      <div className="flex w-full min-w-0 flex-col [overflow-wrap:anywhere] md:mt-3 md:gap-0.5">
        {editable ? (
          <>
            <h1 className="sr-only">{name.input.value}</h1>
            <GrowingField
              aria-label="Name"
              maxLength={24}
              readOnly={readOnly}
              className={nameClass}
              {...name.input}
            />
            <GrowingField
              aria-label="Role"
              readOnly={readOnly}
              className={roleClass}
              {...role.input}
            />
          </>
        ) : (
          <>
            <h1 className={nameClass}>{employee.name}</h1>
            <p className={roleClass}>{employee.title}</p>
          </>
        )}
      </div>
    </div>
  );
});
