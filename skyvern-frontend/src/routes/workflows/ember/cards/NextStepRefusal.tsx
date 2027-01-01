import { ExclamationTriangleIcon } from "@radix-ui/react-icons";
import { isAxiosError } from "axios";
import type { ReactNode } from "react";

import { usePageSlots } from "@/store/PageSlots";

import { Marked, Rest, Words } from "./nextStepParts";
import { isClientError } from "./runGroup";

const NO_REASON = "That did not work. Please try again.";

function serverText(error: unknown): string {
  const detail = isAxiosError<{ detail?: unknown }>(error)
    ? error.response?.data?.detail
    : null;
  return typeof detail === "string" ? detail : NO_REASON;
}

type Props = Readonly<{ error: unknown; children?: ReactNode }>;

// What the server said no to. The children are the button that tries it again.
export function NextStepRefusal({ error, children }: Props) {
  const { nextStepRefusal: Refusal } = usePageSlots();
  if (Refusal && isClientError(error)) {
    return <Refusal error={error}>{children}</Refusal>;
  }
  return (
    <>
      <Rest>
        <Words role="alert">
          {isClientError(error) ? serverText(error) : NO_REASON}
        </Words>
      </Rest>
      {children}
    </>
  );
}

// A button that starts the agent, below the reason why its last press did not. Each start reads what exists before it
// creates anything, or repeats its key, so a second press is safe once the server is done with the first one: `again`
// is what the person does until then.
export function NextStepStart({
  error,
  again = "Press again in a minute.",
  children,
}: Props & Readonly<{ again?: ReactNode }>) {
  if (!error) return <>{children}</>;
  if (isClientError(error)) {
    return <NextStepRefusal error={error}>{children}</NextStepRefusal>;
  }
  return (
    <>
      <Marked
        icon={
          <ExclamationTriangleIcon
            aria-hidden
            className="text-amber-700 dark:text-yellow-400"
          />
        }
      >
        <Words role="alert" className="text-pretty">
          Our server didn't answer. {again}
        </Words>
      </Marked>
      {children}
    </>
  );
}
