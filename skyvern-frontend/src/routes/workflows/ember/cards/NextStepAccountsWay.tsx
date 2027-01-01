import { ExclamationTriangleIcon, ReloadIcon } from "@radix-ui/react-icons";
import { isAxiosError } from "axios";
import { Fragment, useState } from "react";
import { Link } from "react-router-dom";

import type { WorkflowApiResponse } from "@/routes/workflows/types/workflowTypes";
import type { NextStepWayProps } from "@/store/PageSlots";

import { AppliedCheck } from "./cardChrome";
import type { AccountsForm, RunGroupItem } from "./nextStepAccounts";
import { FailedLine, NextStepListForm } from "./NextStepListForm";
import { FailedLogin, NextStepLoginsForm } from "./NextStepLoginsForm";
import {
  Act,
  Explains,
  InlineLink,
  Marked,
  Rest,
  Rows,
  Statement,
} from "./nextStepParts";
import { NextStepRefusal, NextStepStart } from "./NextStepRefusal";
import {
  goesOn,
  isClientError,
  isOver,
  useGroup,
  type Group,
} from "./runGroup";
import { useStartRunGroup } from "./useStartRunGroup";

type Props = NextStepWayProps & { form: AccountsForm };

function AccountsEditor({ run, workflowPermanentId, ...props }: Props) {
  const { mutate, isPending, error } = useStartRunGroup(workflowPermanentId);
  // The server may have started these items, and no later refusal or edit of the agent rules that out.
  const [unclear, setUnclear] = useState<{
    form: AccountsForm;
    list: RunGroupItem[];
  } | null>(null);
  const form = unclear?.form ?? props.form;
  const shared = { disabled: isPending, locked: unclear !== null };

  function actions(items: RunGroupItem[]) {
    const list =
      unclear?.list ??
      items.map(({ key, parameters }) => ({
        key,
        parameters: { ...form.payload, ...parameters },
      }));
    return (
      <NextStepStart
        error={error}
        again={
          <>
            {list.length > 1 ? "Some" : "It"} may have started, so check{" "}
            <InlineLink newTab to="/runs">
              Runs
            </InlineLink>{" "}
            before you press again.
          </>
        }
      >
        <Act
          busy={isPending}
          disabled={!list.length}
          onClick={() =>
            mutate(
              {
                items: list,
                columns:
                  form.kind === "list"
                    ? form.parameters.map(({ key }) => key)
                    : undefined,
              },
              {
                onError: (failure) => {
                  if (!isClientError(failure)) setUnclear({ form, list });
                },
              },
            )
          }
        >
          {list.length > 1 ? `Run all ${list.length}` : "Run it"}
        </Act>
      </NextStepStart>
    );
  }

  return form.kind === "logins" ? (
    <NextStepLoginsForm
      form={form}
      testedId={String(run.parameters[form.parameter.key])}
      {...shared}
    >
      {actions}
    </NextStepLoginsForm>
  ) : (
    <NextStepListForm
      key={JSON.stringify(
        form.parameters.map((p) => [p.key, p.workflow_parameter_type]),
      )}
      workflow={run.workflow}
      parameters={form.parameters}
      {...shared}
    >
      {actions}
    </NextStepListForm>
  );
}

function AccountsStart(props: Props) {
  const [open, setOpen] = useState(false);
  function choose() {
    props.onChosen();
    setOpen(true);
  }

  if (open) return <AccountsEditor {...props} />;
  if (props.mainLabel) return <Act onClick={choose}>{props.mainLabel}</Act>;
  const logins = props.form.kind === "logins";
  return (
    <>
      <Explains>
        {logins
          ? "The same job for each login that you pick."
          : "Paste your list, and the agent runs once for each line."}
      </Explains>
      <Act variant="outline" onClick={choose}>
        {logins ? "Pick logins" : "Paste a list"}
      </Act>
    </>
  );
}

function howTheyEnded(
  count: number,
  total: number,
  end: string,
  mayHaveActed: boolean,
): string {
  const one = count === 1;
  const again = `run ${one ? "it" : "them"} again.`;
  return mayHaveActed
    ? `${count} of ${total} ${end}. Check the results before you ${again}`
    : `${count} of ${total} ${end} before ${one ? "it" : "they"} did anything. You can ${again}`;
}

function GroupProgress({
  group,
  columns,
  workflow,
}: {
  group: Group;
  // The inputs that a pasted list filled. Without them, these are the runs of logins.
  columns?: ReadonlyArray<string>;
  workflow: WorkflowApiResponse;
}) {
  const total = group.items.length;
  const ended = group.items.filter((item) => !goesOn(item));
  // A "failed" or "canceled" run did nothing. An "unknown" one may have acted, and counts as finished when it
  // completed.
  const unknown = ended.filter(
    (item) => item.outcome === "unknown" && item.run_status !== "completed",
  );
  const stopped = [
    {
      end: "failed",
      mayHaveActed: true,
      items: unknown.filter((item) => item.run_status !== "canceled"),
    },
    {
      end: "failed",
      mayHaveActed: false,
      items: ended.filter((item) => item.outcome === "failed"),
    },
    {
      end: "canceled",
      mayHaveActed: true,
      items: unknown.filter((item) => item.run_status === "canceled"),
    },
    {
      end: "canceled",
      mayHaveActed: false,
      items: ended.filter((item) => item.outcome === "canceled"),
    },
  ].filter(({ items }) => items.length > 0);
  const finished = ended.length - stopped.flatMap(({ items }) => items).length;
  const over = isOver(group);
  let icon = null;
  if (over) {
    icon = <AppliedCheck />;
  } else if (group.status !== "paused") {
    icon = (
      <ReloadIcon
        aria-hidden
        className="size-3.5 animate-spin text-muted-foreground"
      />
    );
  }
  return (
    <>
      {!over || !stopped.length ? (
        <Marked icon={icon}>
          <Statement>
            {finished} of {total} finished.
          </Statement>
        </Marked>
      ) : null}
      {stopped.map(({ end, mayHaveActed, items }) => (
        <Fragment key={`${end} ${mayHaveActed}`}>
          <Marked
            icon={
              <ExclamationTriangleIcon
                aria-hidden
                className="text-amber-700 dark:text-yellow-400"
              />
            }
          >
            <Statement>
              {howTheyEnded(items.length, total, end, mayHaveActed)}
            </Statement>
          </Marked>
          <Rest>
            <Rows className={columns ? "max-h-44" : "max-h-64"}>
              {items.map((item) =>
                columns ? (
                  <FailedLine
                    key={item.key}
                    item={item}
                    columns={columns}
                    workflow={workflow}
                  />
                ) : (
                  <FailedLogin key={item.key} item={item} />
                ),
              )}
            </Rows>
          </Rest>
        </Fragment>
      ))}
    </>
  );
}

export function NextStepAccountsWay({
  form,
  groupId,
  columns,
  ...props
}: NextStepWayProps & {
  form: AccountsForm | null;
  groupId: string | null;
  columns?: ReadonlyArray<string>;
}) {
  const { data, error } = useGroup(groupId, "nextStepRunGroup");
  const missing = isAxiosError(error) && error.response?.status === 404;

  if (missing && !form) return <NextStepRefusal error={error} />;
  if (!groupId || missing) {
    return form ? <AccountsStart {...props} form={form} /> : null;
  }
  return (
    <>
      {data ? (
        <GroupProgress
          group={data}
          columns={columns}
          workflow={props.run.workflow}
        />
      ) : null}
      {error ? <NextStepRefusal error={error} /> : null}
      <Rest>
        <Link
          className="inline-flex min-w-0 items-center self-start text-sm underline underline-offset-2 max-md:min-h-10"
          to={`/run-groups/${groupId}`}
        >
          Open results
        </Link>
      </Rest>
      {form && data && isOver(data) ? (
        <AccountsStart key={groupId} {...props} form={form} mainLabel={null} />
      ) : null}
    </>
  );
}
