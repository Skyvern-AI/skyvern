import { useState } from "react";

import {
  ChevronDownIcon,
  ChevronRightIcon,
  PlusIcon,
} from "@radix-ui/react-icons";

import { integrationLogo } from "@/components/icons/integrationLogos";
import {
  hasGoogleOAuthCredentialScopes,
  isGoogleOAuthCredentialActive,
  useGoogleOAuthCredentials,
} from "@/hooks/useGoogleOAuthCredentials";
import {
  hasMicrosoftOAuthCredentialScopes,
  isMicrosoftOAuthCredentialActive,
  useMicrosoftOAuthCredentials,
} from "@/hooks/useMicrosoftOAuthCredentials";
import { useIntegrationAccounts } from "@/hooks/useIntegrationAccounts";
import { isConnectionProvider } from "@/hooks/useOAuthConnections";

import {
  builtInBlockFor,
  integrationActionTitle,
  type IntegrationCatalogEntryWithActions,
} from "../nodes/IntegrationActionNode/types";
import { isEmailAction } from "../nodes/IntegrationActionNode/emailProviderBlocks";
import { workflowBlockTitle } from "../nodes/types";
import {
  appAccountStatus,
  appRowMeta,
  appRows,
  matchingAppActions,
} from "./appLibrary";
import { useOpenTriggers } from "../../studio/useStudioPanes";

function AppBadge({ entry }: { entry: IntegrationCatalogEntryWithActions }) {
  const Logo = integrationLogo(entry.logo);
  return (
    <div
      aria-hidden
      className="flex h-[2.75rem] w-[2.75rem] shrink-0 items-center justify-center rounded border border-border text-sm font-semibold dark:border-slate-600"
    >
      {Logo ? <Logo className="size-6" /> : entry.name.charAt(0).toUpperCase()}
    </div>
  );
}

type Props = {
  catalog: readonly IntegrationCatalogEntryWithActions[];
  search: string;
  emailProviderBlocks?: boolean;
  onAdd: (integrationAction: {
    integrationId: string;
    actionId: string;
  }) => void;
};

// Search shows matching actions across apps; otherwise the Apps group with expandable rows.
function LibraryApps({
  catalog,
  search,
  onAdd,
  emailProviderBlocks = false,
}: Props) {
  const hasActions = (
    matches: (entry: IntegrationCatalogEntryWithActions) => boolean,
  ) => catalog.some((entry) => matches(entry) && entry.actions?.length);
  const google = useGoogleOAuthCredentials({
    enabled: hasActions((entry) => entry.oauthProvider === "google"),
  });
  const microsoft = useMicrosoftOAuthCredentials({
    enabled: hasActions((entry) => entry.oauthProvider === "microsoft"),
  });
  const accounts = useIntegrationAccounts({
    enabled: hasActions(
      (entry) =>
        entry.status === "live" && isConnectionProvider(entry.oauthProvider),
    ),
  });
  const [expandedApp, setExpandedApp] = useState<string | null>(null);
  // Triggers are not blocks: a trigger row opens the agent's add-trigger menu, which only Cloud provides for a changeable agent.
  const openTriggerMenu = useOpenTriggers();
  const canOpenTriggers = openTriggerMenu.available;
  const openTriggers = () => openTriggerMenu.open(null);
  const apps = appRows(catalog, (entry) => {
    const scopes = entry.capabilityScopes ?? entry.requiredScopes ?? [];
    if (entry.oauthProvider === "google") {
      if (!google.isSuccess) return undefined;
      return google.credentials.some(
        (credential) =>
          isGoogleOAuthCredentialActive(credential) &&
          hasGoogleOAuthCredentialScopes(credential, scopes),
      );
    }
    if (entry.oauthProvider === "microsoft") {
      if (!microsoft.isSuccess) return undefined;
      return microsoft.credentials.some(
        (credential) =>
          isMicrosoftOAuthCredentialActive(credential) &&
          hasMicrosoftOAuthCredentialScopes(credential, scopes),
      );
    }
    if (isConnectionProvider(entry.oauthProvider)) {
      if (!accounts.isSuccess) return undefined;
      const state = accounts.data.find(
        (status) => status.id === entry.id,
      )?.state;
      return state === "unknown" ? undefined : state === "connected";
    }
    return false;
  });

  if (search) {
    return (
      <>
        {matchingAppActions(apps, search).map(
          ({ entry, action, connected }) => {
            const builtIn =
              emailProviderBlocks && isEmailAction(entry, action)
                ? null
                : builtInBlockFor(action);
            return (
              <button
                type="button"
                key={`${entry.id}:${action.id}`}
                data-testid={`block-library-app-action-${entry.id}-${action.id}`}
                className="flex w-full min-w-0 items-center justify-between gap-2 rounded-sm bg-slate-elevation4 p-4 text-left hover:bg-slate-elevation5"
                onClick={() =>
                  onAdd({
                    integrationId: entry.id,
                    actionId: action.id,
                  })
                }
              >
                <div className="flex min-w-0 gap-2">
                  <AppBadge entry={entry} />
                  <div className="flex min-w-0 flex-col gap-1">
                    <span className="min-w-0 truncate text-base">
                      {integrationActionTitle(entry, action)}
                    </span>
                    <span className="min-w-0 text-xs text-slate-600 dark:text-slate-400">
                      {[
                        builtIn
                          ? `${workflowBlockTitle[builtIn.blockType]} block`
                          : null,
                        appAccountStatus({ entry, connected }),
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </span>
                  </div>
                </div>
                <PlusIcon className="size-6 shrink-0" />
              </button>
            );
          },
        )}
      </>
    );
  }
  return (
    <>
      <div className="pt-2 text-xs font-semibold uppercase tracking-wider text-slate-600 dark:text-slate-400">
        Apps
      </div>
      {apps.map((row) => {
        const { entry } = row;
        const actions = entry.actions ?? [];
        const triggers = canOpenTriggers ? (entry.triggers ?? []) : [];
        const canExpand = actions.length + triggers.length > 0;
        const expanded = canExpand && expandedApp === entry.id;
        return (
          <div
            key={entry.id}
            className="overflow-hidden rounded-sm bg-slate-elevation4"
          >
            <button
              type="button"
              disabled={!canExpand}
              aria-expanded={canExpand ? expanded : undefined}
              data-testid={`block-library-app-${entry.id}`}
              className="flex w-full min-w-0 items-center gap-2 p-4 text-left enabled:hover:bg-slate-elevation5 disabled:cursor-default"
              onClick={() => setExpandedApp(expanded ? null : entry.id)}
            >
              <AppBadge entry={entry} />
              <div className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="min-w-0 truncate text-base">{entry.name}</span>
                <span className="min-w-0 truncate text-xs text-slate-600 dark:text-slate-400">
                  {appRowMeta(row)}
                </span>
              </div>
              {canExpand ? (
                expanded ? (
                  <ChevronDownIcon className="size-4 shrink-0" />
                ) : (
                  <ChevronRightIcon className="size-4 shrink-0" />
                )
              ) : null}
            </button>
            {expanded ? (
              <>
                {actions.map((action) => {
                  const builtIn =
                    emailProviderBlocks && isEmailAction(entry, action)
                      ? null
                      : builtInBlockFor(action);
                  return (
                    <button
                      type="button"
                      key={action.id}
                      data-testid={`block-library-app-action-${entry.id}-${action.id}`}
                      className="flex w-full min-w-0 items-center gap-2 border-t border-border py-2.5 pl-16 pr-4 text-left text-sm hover:bg-slate-elevation5 dark:border-slate-700"
                      onClick={() =>
                        onAdd({ integrationId: entry.id, actionId: action.id })
                      }
                    >
                      <span className="min-w-0 flex-1 truncate">
                        {action.name}
                      </span>
                      {builtIn ? (
                        <span className="shrink-0 text-xs text-slate-600 dark:text-slate-400">
                          {workflowBlockTitle[builtIn.blockType]} block
                        </span>
                      ) : null}
                      <PlusIcon className="size-5 shrink-0" />
                    </button>
                  );
                })}
                {triggers.map((trigger) => (
                  <button
                    type="button"
                    key={trigger.id}
                    data-testid={`block-library-app-trigger-${entry.id}-${trigger.id}`}
                    className="flex w-full min-w-0 items-center gap-2 border-t border-border py-2.5 pl-16 pr-4 text-left text-sm hover:bg-slate-elevation5 dark:border-slate-700"
                    onClick={openTriggers}
                  >
                    <span className="min-w-0 flex-1 truncate">
                      {trigger.name}
                    </span>
                    <span className="text-xs text-slate-600 dark:text-slate-400">
                      Trigger
                    </span>
                    <PlusIcon className="size-5 shrink-0" />
                  </button>
                ))}
              </>
            ) : null}
          </div>
        );
      })}
      <a
        href="/integrations"
        target="_blank"
        rel="noreferrer"
        className="block px-1 py-1 text-sm text-slate-600 underline-offset-4 hover:underline dark:text-slate-400"
      >
        Browse all apps
      </a>
    </>
  );
}

export { LibraryApps };
