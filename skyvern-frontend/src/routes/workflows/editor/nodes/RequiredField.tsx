import {
  createContext,
  useContext,
  useId,
  useState,
  type ReactNode,
} from "react";
import { useRequiredAttemptStore } from "./useRequiredAttemptStore";

type RequiredFieldAria = {
  "aria-required"?: boolean;
  "aria-invalid"?: boolean;
  "aria-describedby"?: string;
};

const RequiredFieldContext = createContext<RequiredFieldAria>({});

// eslint-disable-next-line react-refresh/only-export-components
export function useRequiredFieldAria() {
  return useContext(RequiredFieldContext);
}

export function RequiredMark() {
  return (
    <span className="ml-0.5 text-destructive" aria-label="required">
      *
    </span>
  );
}

export function RequiredWhenEmpty({
  empty,
  enabled = true,
  required = false,
  saved = false,
  attempted,
  attemptStart,
  fieldKey,
  children,
}: {
  empty: boolean;
  enabled?: boolean;
  required?: boolean;
  saved?: boolean;
  attempted?: boolean;
  attemptStart?: number;
  fieldKey?: string;
  children: ReactNode | ((aria: RequiredFieldAria) => ReactNode);
}) {
  const errorId = useId();
  const attempts = useRequiredAttemptStore((state) => state.attempts);
  const [initialAttempts] = useState(attempts);
  const [touched, setTouched] = useState(false);
  const previouslyTouched = useRequiredAttemptStore((state) =>
    fieldKey ? state.touched.has(fieldKey) : false,
  );
  const show =
    empty &&
    (saved ||
      touched ||
      previouslyTouched ||
      (attempted ?? attempts > (attemptStart ?? initialAttempts)));
  const aria = {
    ...(required ? { "aria-required": true } : {}),
    ...(show ? { "aria-invalid": true, "aria-describedby": errorId } : {}),
  };
  if (!enabled) return typeof children === "function" ? children({}) : children;
  return (
    <div
      className="space-y-1"
      onBlur={(event) => {
        if (
          !event.currentTarget.contains(event.relatedTarget) &&
          !event.currentTarget.querySelector(
            '[role="combobox"][aria-expanded="true"]',
          )
        ) {
          setTouched(true);
          if (fieldKey) useRequiredAttemptStore.getState().touch(fieldKey);
        }
      }}
    >
      <div
        className={
          show
            ? "[&_button.w-full]:border-destructive [&_button[role=combobox]]:border-destructive [&_input]:border-destructive [&_textarea]:border-destructive"
            : undefined
        }
      >
        <RequiredFieldContext.Provider value={aria}>
          {typeof children === "function" ? children(aria) : children}
        </RequiredFieldContext.Provider>
      </div>
      {show ? (
        <p id={errorId} className="text-xs font-medium text-destructive">
          Required
        </p>
      ) : null}
    </div>
  );
}
