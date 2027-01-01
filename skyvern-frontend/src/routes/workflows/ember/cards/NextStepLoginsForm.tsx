import { useState, type ReactNode } from "react";
import { useDebounce } from "use-debounce";

import { isPasswordCredential, type CredentialApiResponse } from "@/api/types";
import { TableSearchInput } from "@/components/TableSearchInput";
import { Checkbox } from "@/components/ui/checkbox";
import { CredentialsModal } from "@/routes/credentials/CredentialsModal";
import { CredentialModalTypes } from "@/routes/credentials/useCredentialModalState";
import { useCredentialsQuery } from "@/routes/workflows/hooks/useCredentialsQuery";
import { useCredentialQuery } from "@/routes/workflows/hooks/useCredentialQuery";
import { cn } from "@/util/utils";

import { AppliedCheck } from "./cardChrome";
import { ICON_COLUMN } from "./cardLayout";
import {
  LIMIT_NOTE,
  MAX_RUNS,
  type AccountsForm,
  type RunGroupItem,
} from "./nextStepAccounts";
import { FOCUS_RING, Note, Press, Rows } from "./nextStepParts";
import { NextStepRefusal } from "./NextStepRefusal";
import type { GroupItem } from "./runGroup";

const LOGIN_LINE =
  "flex min-w-0 items-center gap-2.5 px-3 py-2 max-md:min-h-11";
const PASSWORDS = {
  credential_type: "password",
  page: 1,
  page_size: 100,
} as const;

type Login = { id: string; name: string; user?: string };

function toLogin({
  credential_id,
  name,
  credential,
}: CredentialApiResponse): Login {
  return {
    id: credential_id,
    name,
    user:
      credential && isPasswordCredential(credential) ? credential.username : "",
  };
}

function Login({ name, user }: Login) {
  return (
    <span className="flex min-w-0 flex-col text-xs leading-4 max-md:text-[13px]">
      <span className="truncate font-medium text-foreground">{name}</span>
      <span className="truncate text-muted-foreground">{user}</span>
    </span>
  );
}

export function FailedLogin({ item }: { item: GroupItem }) {
  // The platform later removes the login's id from an old group.
  const id = item.key.startsWith("cred_") ? item.key : undefined;
  const { data, error } = useCredentialQuery(id, { retry: false });
  return (
    <li className={LOGIN_LINE}>
      {data && !error ? (
        <Login {...toLogin(data)} />
      ) : (
        <Login
          id={item.key}
          name={id ? "Saved login" : `Login ${item.position + 1}`}
        />
      )}
    </li>
  );
}

type Props = Readonly<{
  form: Extract<AccountsForm, { kind: "logins" }>;
  testedId: string;
  disabled: boolean;
  // The runs of the picked logins may have started already, so the pick can't change any more.
  locked: boolean;
  children: (items: RunGroupItem[]) => ReactNode;
}>;

export function NextStepLoginsForm({
  form,
  testedId,
  disabled,
  locked,
  children,
}: Props) {
  const [adding, setAdding] = useState(false);
  const [picked, setPicked] = useState(() => new Map<string, Login>());
  const [search, setSearch] = useState("");
  const query = search.trim();
  const [term] = useDebounce(query, 300);
  const all = useCredentialsQuery({ ...PASSWORDS, enabled: true });
  const results = useCredentialsQuery({
    ...PASSWORDS,
    enabled: !!term,
    search: term || undefined,
  });
  const page = query && term ? results : all;
  const { data: worked } = useCredentialQuery(testedId, { retry: false });
  const full = picked.size >= MAX_RUNS;
  const logins = new Map<string, Login>();
  for (const item of page.data ?? []) {
    logins.set(item.credential_id, toLogin(item));
  }
  // A new login or a search result may not be on the first page.
  if (!query) {
    for (const [id, login] of picked) {
      if (!logins.has(id)) logins.set(id, login);
    }
  }
  logins.delete(testedId);

  function select(login: Login, checked: boolean) {
    setPicked((current) => {
      const next = new Map(current);
      if (!checked) next.delete(login.id);
      else if (next.size < MAX_RUNS && login.id !== testedId) {
        next.set(login.id, login);
      }
      return next;
    });
  }

  const start = children(
    [...picked.keys()].sort().map((id) => ({
      key: id,
      parameters: { [form.parameter.key]: id },
    })),
  );
  if (locked) {
    return (
      <>
        <Rows className="max-h-64">
          {Array.from(picked.values(), (login) => (
            <li key={login.id} className={LOGIN_LINE}>
              <Login {...login} />
            </li>
          ))}
        </Rows>
        {start}
      </>
    );
  }

  return (
    <>
      <fieldset
        data-form
        tabIndex={-1}
        aria-label="Pick logins"
        disabled={disabled}
        className={cn("flex min-w-0 flex-col gap-2.5", FOCUS_RING)}
      >
        {(all.data?.length ?? 0) > 8 || search ? (
          <TableSearchInput
            value={search}
            onChange={setSearch}
            placeholder="Search logins"
            title="Search logins"
          />
        ) : null}
        <Rows>
          <li className={LOGIN_LINE}>
            <span className={ICON_COLUMN}>
              <AppliedCheck />
              <span className="sr-only">Worked</span>
            </span>
            {worked ? (
              <Login {...toLogin(worked)} />
            ) : (
              <Login id={testedId} name="Tested login" />
            )}
          </li>
          {Array.from(logins.values(), (login) => (
            <li key={login.id}>
              <label
                className={cn(LOGIN_LINE, "cursor-pointer hover:bg-accent")}
              >
                <span className={ICON_COLUMN}>
                  <Checkbox
                    checked={picked.has(login.id)}
                    disabled={full && !picked.has(login.id)}
                    onCheckedChange={(checked) =>
                      select(login, checked === true)
                    }
                  />
                </span>
                <Login {...login} />
              </label>
            </li>
          ))}
          <li>
            <Press
              variant="ghost"
              disabled={full}
              className="w-full justify-start max-md:h-11"
              onClick={() => setAdding(true)}
            >
              Add login
            </Press>
          </li>
        </Rows>
        {page.error ? <NextStepRefusal error={page.error} /> : null}
        {page.data?.length === PASSWORDS.page_size ? (
          <Note>
            Showing the first 100. Narrow the search if yours isn't listed.
          </Note>
        ) : null}
        {full ? <Note>{LIMIT_NOTE}</Note> : null}
        {adding ? (
          <CredentialsModal
            isOpen
            onOpenChange={setAdding}
            overrideType={CredentialModalTypes.PASSWORD}
            defaultTestUrl={form.loginUrl ?? undefined}
            onCredentialCreated={(id, name) => {
              select({ id, name: name || "New login" }, true);
              setSearch("");
              setAdding(false);
            }}
          />
        ) : null}
      </fieldset>
      {start}
    </>
  );
}
