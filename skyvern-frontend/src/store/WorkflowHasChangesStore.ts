import { useWorkflowParametersStore } from "./WorkflowParametersStore";
import { getInitialParameters } from "@/routes/workflows/editor/utils";
import {
  selectEditorMutationLocked,
  AUTHORING_SAVE_MESSAGE,
  SAVE_STALE_MESSAGE,
  beginSaveTransaction,
  canInitializeWorkflow,
  finishSaveTransaction,
  getWorkflowLockMessage,
  isYamlCommitOwnerCurrent,
  markWorkflowSavePersisting,
  markWorkflowSaveSettled,
  refuseMutationDuringYamlCommit,
  EMBER_CHANGE_PENDING_MESSAGE,
  useWorkflowYamlEditorStore,
  type YamlCommitContext,
  type YamlCommitOwner,
} from "./WorkflowYamlEditorStore";
import { applyYamlCommitMetadata } from "./WorkflowTitleStore";
import { AxiosError } from "axios";
import { useEffect, useRef, useState } from "react";
import { create } from "zustand";
import { useEmberProposalStore } from "@/store/EmberProposalStore";
import {
  type QueryClient,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { usePostHog } from "posthog-js/react";

import { getClient } from "@/api/AxiosClient";
import { queryClient } from "@/api/QueryClient";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useLogging } from "@/hooks/useLogging";
import { flushBufferedEditorEdits } from "@/hooks/useDeferredLockedEdit";
import { toBackendYaml } from "@/util/backendYaml";
import type { AppNode } from "@/routes/workflows/editor/nodes";
import { buildWorkflowSaveRequest } from "@/routes/workflows/editor/workflowYamlDocument";
import { YamlCommitError } from "@/routes/workflows/editor/workflowVersionFromSaveData";
import {
  blankMaskedHeaderValues,
  SECRET_HEADER_MASK,
} from "@/util/secretHeaders";
import {
  type BlockYAML,
  type ParameterYAML,
} from "@/routes/workflows/types/workflowYamlTypes";
import type {
  WorkflowApiResponse,
  WorkflowSettings,
} from "@/routes/workflows/types/workflowTypes";

type SaveData = {
  parameters: Array<ParameterYAML>;
  blocks: Array<BlockYAML>;
  workflowDefinitionVersion: number;
  title: string;
  description: string | null;
  settings: WorkflowSettings;
  workflow: WorkflowApiResponse;
};

type WorkflowHasChangesStore = {
  getSaveData: () => SaveData | null;
  // The draft's steps, which Save checks while no canvas holds them.
  draftNodes: Array<AppNode>;
  hydrateSavedSettings:
    | ((
        workflow: WorkflowApiResponse,
        options?: { hydrateGraph?: boolean; keepStartNode?: boolean },
      ) => void)
    | null;
  hasChanges: boolean;
  saveIsPending: boolean;
  saveGeneration: number;
  saveGenerationsByWorkflow: Record<string, number>;
  recordPersistedSave: (workflowPermanentId?: string) => void;
  // The server version each workflow's canvas descends from; a save sends it as its precondition.
  baseVersions: Record<string, number>;
  // That version's CDP headers. The server keeps a hidden value only under its own name.
  baseCdpHeaders: Record<string, Record<string, string>>;
  // The workflow whose last save the server rejected because a newer version exists.
  saveConflict: string | null;
  recordBaseVersion: (
    workflow: Pick<
      WorkflowApiResponse,
      "workflow_permanent_id" | "version" | "cdp_connect_headers"
    >,
  ) => void;
  // Why workflow saves are held (a locked template, or an Accept whose server outcome is unconfirmed), or null.
  saveBlockedReason: string | null;
  saidOkToCodeCacheDeletion: boolean;
  showConfirmCodeCacheDeletion: boolean;
  // Reference-counted flag: multiple concurrent internal updates won't
  // accidentally clear each other. Gate on > 0 in consumers.
  internalUpdateCount: number;
  // Whether the mounted editor canvas has any block node; null when no editor is mounted.
  editorHasBlocks: boolean | null;
  // Whether the mounted editor canvas has a computer_use node (nested ones too); null when no editor is mounted.
  editorHasComputerUseBlock: boolean | null;
  setGetSaveData: (
    getSaveData: () => SaveData,
    draftNodes?: Array<AppNode>,
  ) => void;
  setHasChanges: (
    hasChanges: boolean,
    options?: { fromYamlCommit?: boolean; fromEditorMount?: boolean },
  ) => void;
  setSaveIsPending: (isPending: boolean) => void;
  setSaveBlockedReason: (reason: string | null) => void;
  setSaidOkToCodeCacheDeletion: (saidOkToCodeCacheDeletion: boolean) => void;
  setShowConfirmCodeCacheDeletion: (show: boolean) => void;
  beginInternalUpdate: () => void;
  endInternalUpdate: () => void;
};

interface WorkflowSaveOpts {
  status?: string;
}

const PROPOSAL_SAVE_MESSAGE = "Resolve the Ember proposal before saving.";

function assertWorkflowSaveAllowed(
  yamlCommit?: YamlCommitContext,
  saveOwner?: YamlCommitOwner | null,
): void {
  const blockedReason = useWorkflowHasChangesStore.getState().saveBlockedReason;
  if (blockedReason) {
    toast({
      title: "Save is paused",
      description: blockedReason,
      variant: "destructive",
    });
    throw new YamlCommitError("workflow", blockedReason);
  }
  // Every save path lands here, so a staged Ember proposal can only become durable through Accept.
  if (useEmberProposalStore.getState().proposal) {
    throw new SaveRefusedError(PROPOSAL_SAVE_MESSAGE);
  }
  const state = useWorkflowYamlEditorStore.getState();
  if (state.authoringInProgress) {
    throw new SaveRefusedError(AUTHORING_SAVE_MESSAGE);
  }
  const owner = state.lockKind === "save" ? saveOwner : yamlCommit?.owner;
  if (
    state.emberAcceptance ||
    (state.commitInProgress && (!owner || !isYamlCommitOwnerCurrent(owner)))
  ) {
    throw new SaveRefusedError(getWorkflowLockMessage());
  }
}

const useWorkflowHasChangesStore = create<WorkflowHasChangesStore>(
  (set, get) => {
    let cancelInitializationRetry: (() => void) | undefined;
    return {
      hasChanges: false,
      saveIsPending: false,
      saveBlockedReason: null,
      saveGeneration: 0,
      saveGenerationsByWorkflow: {},
      recordPersistedSave: (
        workflowPermanentId = get().getSaveData()?.workflow
          .workflow_permanent_id,
      ) =>
        set((state) => ({
          saveGeneration: state.saveGeneration + 1,
          saveGenerationsByWorkflow: workflowPermanentId
            ? {
                ...state.saveGenerationsByWorkflow,
                [workflowPermanentId]: state.saveGeneration + 1,
              }
            : state.saveGenerationsByWorkflow,
        })),
      baseVersions: {},
      baseCdpHeaders: {},
      saveConflict: null,
      recordBaseVersion: ({
        workflow_permanent_id,
        version,
        cdp_connect_headers,
      }) =>
        set((state) => ({
          baseVersions: {
            ...state.baseVersions,
            [workflow_permanent_id]: version,
          },
          baseCdpHeaders: {
            ...state.baseCdpHeaders,
            [workflow_permanent_id]: cdp_connect_headers ?? {},
          },
          saveConflict:
            state.saveConflict === workflow_permanent_id
              ? null
              : state.saveConflict,
        })),
      saidOkToCodeCacheDeletion: false,
      showConfirmCodeCacheDeletion: false,
      internalUpdateCount: 0,
      editorHasBlocks: null,
      editorHasComputerUseBlock: null,
      getSaveData: () => null,
      draftNodes: [],
      hydrateSavedSettings: null,
      setGetSaveData: (getSaveData, draftNodes = []) => {
        set({ getSaveData, draftNodes });
      },
      setHasChanges: (hasChanges: boolean, options) => {
        const { commitInProgress, commitOwner, editorOwner } =
          useWorkflowYamlEditorStore.getState();
        // Navigation can mount a new editor owner before the old owner's PUT settles.
        if (
          !options?.fromYamlCommit &&
          !hasChanges &&
          commitInProgress &&
          editorOwner?.active &&
          commitOwner &&
          editorOwner !== commitOwner
        ) {
          cancelInitializationRetry?.();
          cancelInitializationRetry = useWorkflowYamlEditorStore.subscribe(
            (state) => {
              if (state.editorOwner !== editorOwner || !editorOwner.active) {
                cancelInitializationRetry?.();
                cancelInitializationRetry = undefined;
              } else if (!selectEditorMutationLocked(state)) {
                cancelInitializationRetry?.();
                cancelInitializationRetry = undefined;
                get().setHasChanges(false);
              }
            },
          );
          return;
        }
        if (
          !options?.fromYamlCommit &&
          !options?.fromEditorMount &&
          refuseMutationDuringYamlCommit()
        )
          return;
        cancelInitializationRetry?.();
        cancelInitializationRetry = undefined;
        if (hasChanges) useWorkflowYamlEditorStore.getState().bumpRevision();
        set({ hasChanges });
      },
      setSaveIsPending: (isPending: boolean) => {
        set({ saveIsPending: isPending });
      },
      setSaveBlockedReason: (reason) => {
        set({ saveBlockedReason: reason });
      },
      setSaidOkToCodeCacheDeletion: (saidOkToCodeCacheDeletion: boolean) => {
        set({ saidOkToCodeCacheDeletion });
      },
      setShowConfirmCodeCacheDeletion: (show: boolean) => {
        set({ showConfirmCodeCacheDeletion: show });
      },
      beginInternalUpdate: () => {
        set((state) => ({
          internalUpdateCount: state.internalUpdateCount + 1,
        }));
      },
      endInternalUpdate: () => {
        set((state) => ({
          internalUpdateCount: Math.max(0, state.internalUpdateCount - 1),
        }));
      },
    };
  },
);

export class SaveRefusedError extends Error {
  constructor(message = getWorkflowLockMessage()) {
    super(message);
    this.name = "SaveRefusedError";
  }
}

class HiddenHeaderValueError extends SaveRefusedError {}

export class SaveStaleError extends Error {
  constructor() {
    super(SAVE_STALE_MESSAGE);
    this.name = "SaveStaleError";
  }
}

function refuseHiddenHeaderValues(
  field: string,
  headers: Record<string, string> | null | undefined,
  keepMasked: (name: string) => boolean,
) {
  const { blankedNames } = blankMaskedHeaderValues(headers, keepMasked);
  if (blankedNames.length > 0) {
    throw new HiddenHeaderValueError(
      `${field}: enter the real value of ${blankedNames.join(", ")} instead of ***`,
    );
  }
}

const WORKFLOW_SAVE_NOTICE_MS = 30_000;

function getSaveFailureReason(
  error: AxiosError | YamlCommitError | SaveRefusedError | SaveStaleError,
) {
  if (error instanceof SaveStaleError) return "stale";
  if (error instanceof SaveRefusedError) return "refused";
  if (!(error instanceof AxiosError)) return "other";
  const status = error.response?.status;
  if (status === 422) return "validation";
  if (status === 409) return "conflict";
  if (status === undefined) return "network";
  if (status >= 500 && status < 600) return "server";
  return "other";
}

// "Make a Copy" copies the gallery list's version, so a saved template loads the list again.
export function refreshGalleryIfTemplate(
  queryClient: QueryClient,
  workflowPermanentId: string,
) {
  const templates = queryClient.getQueryData<Array<WorkflowApiResponse>>([
    "globalWorkflows",
  ]);
  if (templates?.some((t) => t.workflow_permanent_id === workflowPermanentId)) {
    void queryClient.invalidateQueries({ queryKey: ["globalWorkflows"] });
  }
}

const useWorkflowSave = (opts?: WorkflowSaveOpts) => {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const postHog = usePostHog();
  const logging = useLogging();
  const {
    getSaveData,
    setHasChanges,
    setSaveIsPending,
    setShowConfirmCodeCacheDeletion,
  } = useWorkflowHasChangesStore();

  const commitInProgress = useWorkflowYamlEditorStore(
    (state) => state.commitInProgress,
  );
  const saveWorkflowMutation = useMutation({
    mutationKey: ["saveWorkflow"],
    mutationFn: async (
      override?: Partial<SaveData> & {
        yamlCommit?: YamlCommitContext;
        codeCacheDeletionApproved?: boolean;
      },
    ) => {
      const changes = useWorkflowHasChangesStore.getState();
      const codeCacheDeletionApproved =
        override?.codeCacheDeletionApproved ??
        changes.saidOkToCodeCacheDeletion;
      if (override?.codeCacheDeletionApproved === undefined)
        changes.setSaidOkToCodeCacheDeletion(false);
      assertWorkflowSaveAllowed(override?.yamlCommit);
      if (
        override?.yamlCommit &&
        !isYamlCommitOwnerCurrent(override.yamlCommit.owner)
      )
        return;
      if (!override?.yamlCommit) {
        useWorkflowYamlEditorStore.getState().flushDraft?.();
        flushBufferedEditorEdits();
      }
      const store = useWorkflowYamlEditorStore.getState();
      const owner =
        override?.yamlCommit?.owner ??
        useWorkflowYamlEditorStore.getState().editorOwner;
      if (!override?.yamlCommit && (!owner || !beginSaveTransaction(owner))) {
        throw new SaveRefusedError(
          store.emberAcceptance
            ? EMBER_CHANGE_PENDING_MESSAGE
            : !owner
              ? "The workflow editor is no longer available"
              : undefined,
        );
      }
      const revision = useWorkflowYamlEditorStore.getState().revision;
      let uncertain = false;
      try {
        const base = useWorkflowHasChangesStore.getState().getSaveData();

        if (!base)
          throw new SaveRefusedError(
            "The workflow editor is no longer available",
          );
        if (
          owner &&
          base.workflow.workflow_permanent_id !== owner.workflowPermanentId
        ) {
          throw new SaveRefusedError(
            "The workflow editor changed before saving",
          );
        }
        // YAML-mode saves pass the parsed draft (blocks/parameters/version, plus
        // a corrected finally_block_label) so we persist the edit directly
        // instead of the graph, which lags a commit's async setNodes.
        const saveData: SaveData = override ? { ...base, ...override } : base;

        const client = await getClient(credentialGetter);
        assertWorkflowSaveAllowed(override?.yamlCommit, owner);
        if (
          override?.yamlCommit &&
          !isYamlCommitOwnerCurrent(override.yamlCommit.owner)
        )
          return;
        if (
          owner &&
          (!isYamlCommitOwnerCurrent(owner) ||
            useWorkflowYamlEditorStore.getState().revision !== revision)
        ) {
          throw new SaveRefusedError(
            "The workflow editor changed before saving",
          );
        }
        // Explicit nulls clear only annotations that were present in the loaded version.
        const requestBody = buildWorkflowSaveRequest(saveData, {
          ...opts,
          explicitDocFields: true,
        });
        const changesState = useWorkflowHasChangesStore.getState();
        refuseHiddenHeaderValues(
          "Extra HTTP Headers",
          requestBody.extra_http_headers,
          () => true,
        );
        // The server keeps a hidden value by its header's name, and drops a CDP header silently when the name is new.
        const savedCdpHeaders =
          changesState.baseCdpHeaders[
            saveData.workflow.workflow_permanent_id
          ] ?? saveData.workflow.cdp_connect_headers;
        refuseHiddenHeaderValues(
          "CDP Connect Headers",
          requestBody.cdp_connect_headers,
          (name) => savedCdpHeaders?.[name] === SECRET_HEADER_MASK,
        );

        const yaml = toBackendYaml(requestBody);
        const baseVersion =
          changesState.baseVersions[saveData.workflow.workflow_permanent_id] ??
          saveData.workflow.version;

        if (owner) markWorkflowSavePersisting(owner, baseVersion);
        const requestStartedAt = Date.now();
        const noticeTimer = setTimeout(() => {
          if (!owner) return;
          const state = useWorkflowYamlEditorStore.getState();
          const pending = state.pendingSaves[owner.workflowPermanentId];
          if (pending?.owner !== owner || !pending.persisting) return;
          useWorkflowYamlEditorStore.setState({
            pendingSaves: {
              ...state.pendingSaves,
              [owner.workflowPermanentId]: { ...pending, slow: true },
            },
          });
          logging.warn("Workflow save slow", {
            workflow_permanent_id: saveData.workflow.workflow_permanent_id,
            elapsed_ms: Date.now() - requestStartedAt,
          });
        }, WORKFLOW_SAVE_NOTICE_MS);
        let response;
        try {
          response = await client.put<WorkflowApiResponse>(
            `/workflows/${saveData.workflow.workflow_permanent_id}`,
            yaml,
            {
              headers: {
                "Content-Type": "text/plain",
              },
              params: {
                delete_code_cache_is_ok: codeCacheDeletionApproved
                  ? "true"
                  : "false",
                expected_version: baseVersion,
              },
            },
          );
        } catch (error) {
          if (!(error as AxiosError | null)?.response) {
            uncertain = true;
            if (owner) {
              const state = useWorkflowYamlEditorStore.getState();
              const pending = state.pendingSaves[owner.workflowPermanentId];
              if (pending?.owner === owner)
                useWorkflowYamlEditorStore.setState({
                  pendingSaves: {
                    ...state.pendingSaves,
                    [owner.workflowPermanentId]: { ...pending, slow: true },
                  },
                });
            }
          } else if (owner && !owner.active) {
            const loaded = useWorkflowHasChangesStore
              .getState()
              .getSaveData()?.workflow;
            if (
              loaded?.workflow_permanent_id === owner.workflowPermanentId &&
              hydrateWorkflowEditor(loaded)
            )
              setHasChanges(false, { fromYamlCommit: true });
          }
          throw error;
        } finally {
          clearTimeout(noticeTimer);
        }
        refreshGalleryIfTemplate(
          queryClient,
          saveData.workflow.workflow_permanent_id,
        );
        const cacheSavedWorkflow = () => {
          // Only the detail GET computes effective_default_engine; the PUT omits it.
          queryClient.setQueryData(
            ["workflow", saveData.workflow.workflow_permanent_id],
            (prev?: WorkflowApiResponse) => ({
              ...response.data,
              effective_default_engine:
                "effective_default_engine" in response.data
                  ? response.data.effective_default_engine
                  : prev?.effective_default_engine,
            }),
          );
        };
        if (!owner || owner.active) {
          cacheSavedWorkflow();
          useWorkflowHasChangesStore
            .getState()
            .recordBaseVersion(response.data);
        }
        if (
          !owner ||
          owner.active ||
          useWorkflowYamlEditorStore.getState().editorOwner
            ?.workflowPermanentId === saveData.workflow.workflow_permanent_id
        )
          useWorkflowHasChangesStore
            .getState()
            .recordPersistedSave(saveData.workflow.workflow_permanent_id);
        const activeOwner = useWorkflowYamlEditorStore.getState().editorOwner;
        if (
          owner &&
          !owner.active &&
          activeOwner?.active &&
          activeOwner.workflowPermanentId === owner.workflowPermanentId &&
          hydrateWorkflowEditor(response.data)
        ) {
          cacheSavedWorkflow();
          setHasChanges(false, { fromYamlCommit: true });
        }
        if (owner && !override?.yamlCommit) {
          // An unmounted editor cannot accept metadata, but its acknowledged
          // write still invalidates that workflow's cache.
          if (owner.active) {
            const state = useWorkflowYamlEditorStore.getState();
            if (!isYamlCommitOwnerCurrent(owner) || state.authoringInProgress)
              throw new SaveStaleError();
            if (useWorkflowYamlEditorStore.getState().revision !== revision) {
              const error = new SaveStaleError();
              useWorkflowYamlEditorStore.getState().setError(error.message);
              throw error;
            }
            useWorkflowHasChangesStore
              .getState()
              .hydrateSavedSettings?.(response.data);
            applyYamlCommitMetadata(response.data, {}, true);
            setHasChanges(false, { fromYamlCommit: true });
          }
          if (owner.active) {
            void queryClient.invalidateQueries({
              queryKey: ["workflow", base.workflow.workflow_permanent_id],
            });
            void queryClient.invalidateQueries({ queryKey: ["workflows"] });
            void queryClient.invalidateQueries({
              queryKey: [
                "workflowVersions",
                base.workflow.workflow_permanent_id,
              ],
            });
            void queryClient.invalidateQueries({
              queryKey: ["block-scripts", base.workflow.workflow_permanent_id],
            });
          }
        }
        return response;
      } finally {
        if (owner && !uncertain) {
          markWorkflowSaveSettled(owner);
          if (!override?.yamlCommit || !owner.active)
            finishSaveTransaction(owner);
        }
      }
    },
    onMutate: (override) => {
      const store = useWorkflowYamlEditorStore.getState();
      const owner = override?.yamlCommit?.owner ?? store.editorOwner;
      const saveData = getSaveData();
      return {
        owner,
        revision: store.revision,
        workflowPermanentId:
          owner?.workflowPermanentId ??
          saveData?.workflow.workflow_permanent_id,
        organizationId: saveData?.workflow.organization_id,
        startedAt: Date.now(),
      };
    },
    onSuccess: (_response, override, context) => {
      if (context?.owner && !context.owner.active) return;
      if (
        override?.yamlCommit &&
        !isYamlCommitOwnerCurrent(override.yamlCommit.owner)
      )
        return;
      if (
        override?.yamlCommit &&
        useWorkflowYamlEditorStore.getState().revision !==
          override.yamlCommit.revision
      )
        return;

      const saveData = getSaveData();

      if (!saveData) {
        return;
      }

      postHog.capture("builder.workflow.saved", {
        org_id: saveData.workflow.organization_id,
        workflow_permanent_id: saveData.workflow.workflow_permanent_id,
        block_count: saveData.blocks.length,
        block_types: saveData.blocks.map((b) => b.block_type),
        duration_ms: Math.max(0, Date.now() - context.startedAt),
      });

      toast({
        title: "Changes saved",
        description: "Your changes have been saved",
        variant: "success",
      });
    },
    onError: (
      error: AxiosError | YamlCommitError | SaveRefusedError | SaveStaleError,
      override,
      context,
    ) => {
      const status =
        error instanceof AxiosError ? error.response?.status : undefined;
      const saveData = getSaveData();
      postHog.capture("builder.workflow.save_failed", {
        org_id: context?.organizationId ?? saveData?.workflow.organization_id,
        workflow_permanent_id:
          context?.workflowPermanentId ??
          saveData?.workflow.workflow_permanent_id,
        reason: getSaveFailureReason(error),
        http_status: status ?? null,
      });
      if (status !== undefined && status >= 400 && status < 500) {
        logging.warn("Workflow save rejected", {
          workflow_permanent_id:
            context?.workflowPermanentId ??
            saveData?.workflow.workflow_permanent_id,
          http_status: status,
          error,
        });
      }
      if (context?.owner && !context.owner.active) return;
      if (
        override?.yamlCommit &&
        !isYamlCommitOwnerCurrent(override.yamlCommit.owner)
      )
        return;
      if (status === 409 && context?.workflowPermanentId) {
        useWorkflowHasChangesStore.setState({
          saveConflict: context.workflowPermanentId,
        });
        void queryClient.invalidateQueries({
          queryKey: ["workflowVersions", context.workflowPermanentId],
        });
        return;
      }
      if (
        error instanceof YamlCommitError ||
        error instanceof HiddenHeaderValueError
      ) {
        toast({
          title: "Failed to save agent",
          description: error.message,
          variant: "destructive",
        });
        return;
      }
      if (
        error instanceof SaveRefusedError ||
        error instanceof SaveStaleError
      ) {
        toast({ title: error.message, variant: "destructive" });
        return;
      }
      if (
        context?.owner &&
        useWorkflowYamlEditorStore.getState().pendingSaves[
          context.owner.workflowPermanentId
        ]?.persisting
      )
        return;
      const responseData = error.response?.data as
        | {
            detail?:
              | string
              | Array<{
                  loc?: Array<string | number>;
                  msg?: string;
                  type?: string;
                }>;
          }
        | undefined;
      const rawDetail = responseData?.detail;

      if (
        typeof rawDetail === "string" &&
        rawDetail.startsWith("No confirmation for code cache deletion")
      ) {
        setShowConfirmCodeCacheDeletion(true);
        return;
      }

      let description: string;
      if (typeof rawDetail === "string" && rawDetail) {
        description = rawDetail;
      } else if (Array.isArray(rawDetail) && rawDetail.length > 0) {
        // FastAPI's own 422 responses (e.g. request body validation) return detail
        // as an array; our custom ValidationError handler returns it as a string.
        description = rawDetail
          .map((err) => {
            const loc = err.loc
              ?.filter((part) => part !== "body" && part !== "__root__")
              .join(" -> ");
            return loc ? `${loc}: ${err.msg}` : (err.msg ?? "Unknown error");
          })
          .join("; ");
      } else {
        description =
          "Failed to save agent. Please check your agent configuration and try again.";
      }

      toast({
        title: "Failed to save agent",
        description,
        variant: "destructive",
      });
    },
    onSettled: (_response, _error, _override, context) => {
      if (
        context?.owner &&
        !context.owner.active &&
        context.workflowPermanentId
      ) {
        // The cache outlives the editor, and a failed response can still follow
        // a persisted update. Reopening must fetch the submitted workflow.
        for (const queryKey of [
          ["workflow", context.workflowPermanentId],
          ["workflows"],
          ["block-scripts", context.workflowPermanentId],
        ])
          void queryClient.invalidateQueries({ queryKey });
      }
    },
  });

  useEffect(() => {
    setSaveIsPending(commitInProgress);
  }, [commitInProgress, setSaveIsPending]);

  return saveWorkflowMutation;
};

// A rebuilt canvas gets a new Start node, whose settings fields copy their values once. A save made from a form that
// the Start node shows keeps the node instead, or the form would close.
export function hydrateWorkflowEditor(
  workflow: WorkflowApiResponse,
  options?: { keepStartNode?: boolean },
): boolean {
  const owner = useWorkflowYamlEditorStore.getState().editorOwner;
  const hydrate = useWorkflowHasChangesStore.getState().hydrateSavedSettings;
  if (
    !owner?.active ||
    owner.workflowPermanentId !== workflow.workflow_permanent_id ||
    !hydrate
  )
    return false;
  hydrate(workflow, { hydrateGraph: true, ...options });
  useWorkflowHasChangesStore.getState().recordBaseVersion(workflow);
  applyYamlCommitMetadata(workflow, {}, true);
  return true;
}

function hydrateRestoredWorkflowSave(
  workflow: WorkflowApiResponse,
  owner: YamlCommitOwner,
): boolean {
  const state = useWorkflowYamlEditorStore.getState();
  const pending = state.pendingSaves[owner.workflowPermanentId];
  if (
    !pending?.restored ||
    pending.owner !== owner ||
    workflow.workflow_permanent_id !== owner.workflowPermanentId ||
    state.editorOwner?.workflowPermanentId !== owner.workflowPermanentId
  )
    return false;
  if (!hydrateWorkflowEditor(workflow)) return false;
  useWorkflowHasChangesStore
    .getState()
    .setHasChanges(false, { fromYamlCommit: true });
  markWorkflowSaveSettled(owner);
  finishSaveTransaction(owner);
  return true;
}

export function discardRestoredWorkflowSave(
  owner: YamlCommitOwner,
  workflow: WorkflowApiResponse,
): void {
  hydrateRestoredWorkflowSave(workflow, owner);
}

export function reloadConflictedWorkflow(workflow: WorkflowApiResponse): void {
  if (!hydrateWorkflowEditor(workflow)) return;
  useWorkflowYamlEditorStore.getState().close();
  useWorkflowHasChangesStore
    .getState()
    .setHasChanges(false, { fromYamlCommit: true });
}

export function usePendingWorkflowSaveRecovery(
  workflow: WorkflowApiResponse,
): void {
  const credentialGetter = useCredentialGetter();
  const [recoveryTick, setRecoveryTick] = useState(0);
  const pending = useWorkflowYamlEditorStore(
    (state) => state.pendingSaves[workflow.workflow_permanent_id],
  );
  const hydrate = useWorkflowHasChangesStore(
    (state) => state.hydrateSavedSettings,
  );
  useEffect(() => {
    // Only a reload loses the original PUT response. Live requests retain their reservation.
    if (!pending?.restored || !hydrate) return;
    if (workflow.version > pending.restored.baseVersion) {
      hydrateRestoredWorkflowSave(workflow, pending.owner);
      return;
    }
    if (workflow.version !== pending.restored.baseVersion) return;
    const retryIn =
      WORKFLOW_SAVE_NOTICE_MS - (Date.now() - pending.restored.timestamp);
    if (retryIn > 0) {
      const retry = setTimeout(
        () => setRecoveryTick((tick) => tick + 1),
        retryIn,
      );
      return () => clearTimeout(retry);
    }
    let cancelled = false;
    void (async () => {
      try {
        const client = await getClient(credentialGetter);
        const { data } = await client.get<WorkflowApiResponse>(
          `/workflows/${pending.owner.workflowPermanentId}`,
        );
        if (cancelled) return;
        const currentPending =
          useWorkflowYamlEditorStore.getState().pendingSaves[
            pending.owner.workflowPermanentId
          ];
        if (!currentPending?.restored || currentPending.owner !== pending.owner)
          return;
        const restored = currentPending.restored;
        if (data.version > restored.baseVersion) {
          if (hydrateRestoredWorkflowSave(data, pending.owner)) {
            queryClient.setQueryData(
              ["workflow", data.workflow_permanent_id],
              (prev?: WorkflowApiResponse) => ({
                ...data,
                effective_default_engine:
                  "effective_default_engine" in data
                    ? data.effective_default_engine
                    : prev?.effective_default_engine,
              }),
            );
          }
          return;
        }
        if (
          data.version === restored.baseVersion &&
          hydrateRestoredWorkflowSave(data, pending.owner)
        ) {
          toast({
            title: "Previous save was not saved",
            description:
              "The workflow was reloaded from the server. Your previous changes were not saved.",
            variant: "destructive",
          });
        }
      } catch {
        // Keep the restored save locked until the user retries or reloads.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [workflow, pending, hydrate, recoveryTick, credentialGetter]);
}

export function reflectYamlDraftDirtiness(
  entryHadChanges: boolean,
  draftDirty: boolean,
): void {
  const changes = useWorkflowHasChangesStore.getState();
  const hasChanges = entryHadChanges || draftDirty;
  // A dirty draft re-asserts the flag to invalidate an in-flight save; a clean
  // one that already matches has nothing to write, which also keeps opening
  // YAML during an Ember turn from tripping its edit lock.
  if (!draftDirty && changes.hasChanges === hasChanges) return;
  changes.setHasChanges(hasChanges);
}

export {
  useWorkflowSave,
  useWorkflowHasChangesStore,
  type SaveData as WorkflowSaveData,
};
export function useHydrateWorkflowParameters(
  workflow: WorkflowApiResponse | undefined,
  routeWorkflowPermanentId: string | undefined,
): void {
  const hydratedWorkflowId = useRef<string | null>(null);
  const observedWorkflow = useRef<WorkflowApiResponse>();
  const hydrationLocked = useWorkflowYamlEditorStore(() =>
    routeWorkflowPermanentId
      ? !canInitializeWorkflow(routeWorkflowPermanentId)
      : true,
  );
  const setParameters = useWorkflowParametersStore(
    (state) => state.setParameters,
  );
  useEffect(() => {
    if (
      hydrationLocked ||
      !workflow ||
      workflow.workflow_permanent_id !== routeWorkflowPermanentId
    )
      return;
    // Unlocking a save must not replay the unchanged pre-save response.
    const workflowChanged = observedWorkflow.current !== workflow;
    if (
      useWorkflowParametersStore.getState().parametersWorkflowPermanentId !==
        routeWorkflowPermanentId &&
      (hydratedWorkflowId.current !== routeWorkflowPermanentId ||
        (workflowChanged && !useWorkflowHasChangesStore.getState().hasChanges))
    ) {
      if (
        setParameters(getInitialParameters(workflow), {
          workflowPermanentId: routeWorkflowPermanentId,
        })
      ) {
        hydratedWorkflowId.current = routeWorkflowPermanentId;
        observedWorkflow.current = workflow;
      }
    } else {
      observedWorkflow.current = workflow;
    }
  }, [workflow, routeWorkflowPermanentId, setParameters, hydrationLocked]);
}
