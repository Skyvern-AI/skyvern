import { isAxiosError } from "axios";
import { useCallback, useEffect, useRef, useState } from "react";

import { getClient } from "@/api/AxiosClient";
import { queryClient } from "@/api/QueryClient";
import { getSseClient } from "@/api/sse";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { getErrorDetail } from "@/util/getErrorDetail";

import { adoptDebugSession } from "../hooks/useDebugSessionQuery";
import {
  EMBER_API_PREFIX,
  type EmberAttachedFile,
  type EmberActiveDemonstration,
  type EmberDemonstrationActionUpdate,
  type EmberDemonstrationControlRequest,
  type EmberDemonstrationControlResult,
  type EmberDemonstrationDesktopStep,
  type EmberDemonstrationFileRequestedUpdate,
  type EmberDemonstrationInsertion,
  type EmberDemonstrationSensitiveFieldUpdate,
  type EmberDemonstrationUpdate,
} from "./emberTypes";
import {
  canRecordMac,
  startMacRecording,
  stopMacRecording,
  takeMacSteps,
} from "./macRecording";

const MAC_STEPS_POLL_MS = 400;
// Mac steps go up in batches at most this often, so a long recording stays within the control budget.
const MAC_STEPS_SEND_MS = 2000;
const MAC_FINAL_RETRIES = 2;

type DemonstrationPhase = "idle" | "recording" | "stopped";

type DemonstrationAction = Pick<
  EmberDemonstrationActionUpdate,
  "seq" | "label"
>;

type DemonstrationDone = {
  demonstrationId: string;
  actions: DemonstrationAction[];
  files: EmberAttachedFile[];
};

type CredentialFill = {
  action: "fill_credential";
  credential_id: string;
  selector: string;
  field: "password" | "totp";
};

// Empty until the server names the browser that the recording goes on in.
type BrowserRestart = { browserSessionId?: string };

type UseDemonstrationRecorderOptions = {
  workflowPermanentId: string | undefined;
  browserSessionId: string | null | undefined;
  onDone: (demonstration: DemonstrationDone) => boolean | Promise<boolean>;
  onStartFailed: () => void;
  onMacStartFailed: () => void;
  deleteFile: (fileId: string) => Promise<unknown>;
};

class MacStartCancelled extends Error {}

const NOT_BROWSER_ACTIONS = new Set<string>(["note", "computer_use", "gap"]);

export function useDemonstrationRecorder({
  workflowPermanentId,
  browserSessionId,
  onDone,
  onStartFailed,
  onMacStartFailed,
  deleteFile,
}: UseDemonstrationRecorderOptions) {
  const credentialGetter = useCredentialGetter();
  const [demonstrationId, setDemonstrationId] = useState<string | null>(null);
  const [phase, setPhase] = useState<DemonstrationPhase>("idle");
  const [actions, setActions] = useState<DemonstrationAction[]>([]);
  const actionsRef = useRef<DemonstrationAction[]>([]);
  const [actionCount, setActionCount] = useState(0);
  const [sensitiveField, setSensitiveField] =
    useState<EmberDemonstrationSensitiveFieldUpdate | null>(null);
  // The fill that waits while the person decides whether the browser restarts with the login's fixed IP address.
  const [restartQuestion, setRestartQuestion] = useState<CredentialFill | null>(
    null,
  );
  // Logins that are filled without that question, because the person kept the browser or it could not restart.
  const keptLoginsRef = useRef(new Set<string>());
  // Set from the person's yes until the recording resumes, so the old stream's end does not look like a pause.
  const restartingRef = useRef(false);
  const [restart, setRestart] = useState<BrowserRestart | null>(null);
  const restarting = restart !== null;
  const [fileRequest, setFileRequest] =
    useState<EmberDemonstrationFileRequestedUpdate | null>(null);
  // Every file uploaded for this demonstration, so a discard can delete them.
  const uploadedFileIdsRef = useRef<string[]>([]);
  // The control only queues the attach; the tray stays locked until the recorder reports the outcome.
  const [awaitingFileOutcome, setAwaitingFileOutcome] = useState(false);
  // The files the recorder reports attached; they ride on the Done message.
  const filesRef = useRef<EmberAttachedFile[]>([]);
  const [busy, setBusy] = useState(false);
  const [canFillCredentials, setCanFillCredentials] = useState(false);
  // macAvailable: this demonstration may record the Mac; macWanted: the person chose to; recordsMac: it is recording.
  const [macAvailable, setMacAvailable] = useState(false);
  const [macWanted, setMacWanted] = useState(false);
  const [recordsMac, setRecordsMac] = useState(false);
  // Sends the Mac steps not yet forwarded and stops the Mac recorder; Done runs it before the stop.
  const finishMacRef = useRef<(() => Promise<void>) | null>(null);
  // The last Mac uploads after the Mac stopped recording, which Done waits for before it stops the demonstration.
  const macFlushRef = useRef<Promise<unknown> | null>(null);
  const [hasSkippedSensitiveField, setHasSkippedSensitiveField] =
    useState(false);
  const [limitReached, setLimitReached] = useState(false);
  const [browserRestarted, setBrowserRestarted] = useState(false);
  // The server answers 501 with its reason, for example when it runs several processes without a shared cache.
  const [unavailableReason, setUnavailableReason] = useState<string>();
  const busyRef = useRef(false);
  const streamControllerRef = useRef<AbortController | null>(null);
  const demonstrationIdRef = useRef<string | null>(null);
  const phaseRef = useRef<DemonstrationPhase>("idle");
  // The person chose to show their computer, so the recording outlives the editor's browser.
  const computerRef = useRef(false);
  // Only the browser is left to record, so losing it must stop even a computer recording.
  const macOffRef = useRef(false);
  // The recording goes on, but the editor's current browser is not the one it started with.
  const [browserLost, setBrowserLost] = useState(false);
  const insertionRef = useRef<EmberDemonstrationInsertion>();
  const [insertion, setInsertionState] = useState<
    EmberDemonstrationInsertion | undefined
  >();
  const setInsertion = useCallback(
    (next: EmberDemonstrationInsertion | undefined) => {
      insertionRef.current = next;
      setInsertionState(next);
    },
    [],
  );
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;
  const onStartFailedRef = useRef(onStartFailed);
  onStartFailedRef.current = onStartFailed;
  const onMacStartFailedRef = useRef(onMacStartFailed);
  onMacStartFailedRef.current = onMacStartFailed;
  const deleteFileRef = useRef(deleteFile);
  deleteFileRef.current = deleteFile;
  const sessionRef = useRef({ workflowPermanentId, browserSessionId });

  const updateBusy = useCallback((next: boolean) => {
    busyRef.current = next;
    setBusy(next);
    // The recorder stays busy through a restart, so whatever ends one ends the other.
    if (!next) {
      restartingRef.current = false;
      setRestart(null);
    }
  }, []);

  const updatePhase = useCallback((next: DemonstrationPhase) => {
    phaseRef.current = next;
    setPhase(next);
    if (next !== "recording") setRestartQuestion(null);
  }, []);

  const updateDemonstrationId = useCallback((next: string | null) => {
    demonstrationIdRef.current = next;
    setDemonstrationId(next);
  }, []);

  const clear = useCallback(() => {
    streamControllerRef.current?.abort();
    streamControllerRef.current = null;
    updateDemonstrationId(null);
    updatePhase("idle");
    actionsRef.current = [];
    setActions([]);
    setActionCount(0);
    setSensitiveField(null);
    keptLoginsRef.current.clear();
    setFileRequest(null);
    setAwaitingFileOutcome(false);
    uploadedFileIdsRef.current = [];
    filesRef.current = [];
    setCanFillCredentials(false);
    setMacAvailable(false);
    setMacWanted(false);
    setRecordsMac(false);
    setHasSkippedSensitiveField(false);
    setLimitReached(false);
    setBrowserRestarted(false);
    updateBusy(false);
    computerRef.current = false;
    macOffRef.current = false;
    setBrowserLost(false);
    setInsertion(undefined);
  }, [setInsertion, updateBusy, updateDemonstrationId, updatePhase]);

  const handleStreamFrame = useCallback(
    (frame: EmberDemonstrationUpdate): boolean => {
      switch (frame.type) {
        case "demonstration_started": {
          updateDemonstrationId(frame.demonstration_id);
          setActionCount(frame.action_count);
          setCanFillCredentials(frame.can_fill_credentials);
          const recordable = !!frame.can_record_desktop && canRecordMac();
          setMacAvailable(recordable);
          if (!recordable) macOffRef.current = true;
          updatePhase("recording");
          updateBusy(false);
          return false;
        }
        case "demonstration_action":
          actionsRef.current = [
            ...actionsRef.current.filter((action) => action.seq !== frame.seq),
            frame,
          ].sort((left, right) => left.seq - right.seq);
          setActions(actionsRef.current);
          setActionCount((current) => Math.max(current, frame.seq));
          // Notes, steps on this Mac and gaps are not browser actions, so the saved-credential card stays up.
          if (!NOT_BROWSER_ACTIONS.has(frame.tool_name))
            setSensitiveField(null);
          if (frame.tool_name === "upload_attached_file") {
            setAwaitingFileOutcome(false);
            if (frame.file_id) {
              filesRef.current = [
                ...filesRef.current,
                {
                  file_id: frame.file_id,
                  filename: frame.filename ?? "",
                  available: true,
                },
              ];
            }
            setFileRequest(null);
          }
          return false;
        case "demonstration_file_requested":
          setFileRequest(frame);
          return false;
        case "demonstration_sensitive_field":
          if (frame.field === "other") {
            setHasSkippedSensitiveField(true);
          }
          setSensitiveField(frame);
          setRestartQuestion(null);
          return false;
        case "demonstration_notice":
          if (frame.level === "error") {
            setAwaitingFileOutcome(false);
            toast({
              title: "Could not update the demonstration",
              description: frame.message,
              variant: "destructive",
            });
          }
          return false;
        case "demonstration_stopped":
          if (frame.demonstration_id) {
            updateDemonstrationId(frame.demonstration_id);
          }
          setActionCount(frame.action_count);
          setSensitiveField(null);
          setFileRequest(null);
          setAwaitingFileOutcome(false);
          setHasSkippedSensitiveField(false);
          if (frame.reason === "time_limit") setLimitReached(true);
          if (frame.reason === "event_limit") {
            setLimitReached(true);
            toast({
              title: "This demonstration reached its size limit",
              description:
                "Build the workflow from the captured actions, or discard the demonstration.",
            });
          }
          updatePhase("stopped");
          return true;
      }
    },
    [updateBusy, updateDemonstrationId, updatePhase],
  );

  const openStream = useCallback(
    async (resumeId?: string) => {
      if (!workflowPermanentId || !browserSessionId) return;
      streamControllerRef.current?.abort();
      const controller = new AbortController();
      streamControllerRef.current = controller;
      updateBusy(true);
      setBrowserLost(false);
      if (resumeId) updateDemonstrationId(resumeId);
      try {
        const client = await getSseClient(credentialGetter);
        if (controller.signal.aborted) return;
        await client.postStreaming<EmberDemonstrationUpdate>(
          `${EMBER_API_PREFIX}/demonstration/record`,
          {
            workflow_permanent_id: workflowPermanentId,
            browser_session_id: browserSessionId,
            ...(resumeId ? { demonstration_id: resumeId } : {}),
            ...(!resumeId && computerRef.current ? { computer: true } : {}),
            ...(!resumeId && insertionRef.current
              ? { insertion: insertionRef.current }
              : {}),
          },
          handleStreamFrame,
          { signal: controller.signal },
        );
      } catch (error) {
        if (controller.signal.aborted) return;
        if (demonstrationIdRef.current) {
          updatePhase("stopped");
        } else {
          updatePhase("idle");
          if (!resumeId) onStartFailedRef.current();
        }
        toast({
          title: resumeId
            ? "Could not resume the demonstration"
            : "Could not start the demonstration",
          description:
            error instanceof Error ? error.message : "Please try again.",
          variant: "destructive",
        });
      } finally {
        if (streamControllerRef.current === controller) {
          streamControllerRef.current = null;
          if (!restartingRef.current) updateBusy(false);
        }
      }
    },
    [
      browserSessionId,
      credentialGetter,
      handleStreamFrame,
      updateBusy,
      updateDemonstrationId,
      updatePhase,
      workflowPermanentId,
    ],
  );

  const start = useCallback(
    ({
      insertion: startInsertion,
      computer = false,
    }: {
      insertion?: EmberDemonstrationInsertion;
      computer?: boolean;
    } = {}) => {
      if (busyRef.current) return;
      actionsRef.current = [];
      setActions([]);
      setActionCount(0);
      setSensitiveField(null);
      setCanFillCredentials(false);
      setMacAvailable(false);
      setMacWanted(false);
      setRecordsMac(false);
      setHasSkippedSensitiveField(false);
      setLimitReached(false);
      computerRef.current = computer;
      macOffRef.current = false;
      setInsertion(startInsertion);
      void openStream();
    },
    [openStream, setInsertion],
  );

  const resume = useCallback(
    (id: string) => {
      if (busyRef.current) return;
      if (!macWanted) macOffRef.current = true;
      void openStream(id);
    },
    [macWanted, openStream],
  );

  const sendControl = useCallback(
    async (
      request: Omit<EmberDemonstrationControlRequest, "demonstration_id">,
      id = demonstrationIdRef.current,
    ) => {
      if (!id) throw new Error("No demonstration is active.");
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.post<EmberDemonstrationControlResult>(
        `${EMBER_API_PREFIX}/demonstration/control`,
        { demonstration_id: id, ...request },
      );
      return response.data;
    },
    [credentialGetter],
  );

  const runControl = useCallback(
    async (
      request: Omit<EmberDemonstrationControlRequest, "demonstration_id">,
    ) => {
      if (busyRef.current) return;
      updateBusy(true);
      try {
        return await sendControl(request);
      } catch (error) {
        toast({
          title: "Could not update the demonstration",
          description:
            error instanceof Error ? error.message : "Please try again.",
          variant: "destructive",
        });
      } finally {
        updateBusy(false);
      }
    },
    [sendControl, updateBusy],
  );

  const navigate = useCallback(
    (url: string) => runControl({ action: "navigate", url }),
    [runControl],
  );

  // Done waits on these, so a note sent just before it is queued ahead of the stop.
  const pendingNotesRef = useRef(new Set<Promise<unknown>>());
  const addNote = useCallback(
    async (text: string) => {
      // A dictation pause or click can land after Done started; the recorder would refuse that note anyway.
      if (phaseRef.current !== "recording" || restartingRef.current)
        return false;
      const request = sendControl({ action: "note", text });
      pendingNotesRef.current.add(request);
      try {
        await request;
        return true;
      } catch (error) {
        toast({
          title: "Could not add the note",
          description:
            error instanceof Error ? error.message : "Please try again.",
          variant: "destructive",
        });
        return false;
      } finally {
        pendingNotesRef.current.delete(request);
      }
    },
    [sendControl],
  );

  const fillCredential = useCallback(
    (credentialId: string) => {
      if (
        !sensitiveField ||
        (sensitiveField.field !== "password" && sensitiveField.field !== "totp")
      )
        return;
      const fill: CredentialFill = {
        action: "fill_credential",
        credential_id: credentialId,
        selector: sensitiveField.selector,
        field: sensitiveField.field,
      };
      void runControl(
        keptLoginsRef.current.has(credentialId)
          ? fill
          : { ...fill, restart_browser: "ask" },
      ).then((result) => {
        if (
          result?.restart_browser_question &&
          phaseRef.current === "recording"
        )
          setRestartQuestion(fill);
      });
    },
    [runControl, sensitiveField],
  );

  // Notes and Mac steps still on their way belong to the recording, so they go in before it stops.
  const flushRecording = useCallback(async () => {
    await Promise.allSettled(pendingNotesRef.current);
    await finishMacRef.current?.().catch(() => undefined);
    await macFlushRef.current?.catch(() => undefined);
    macFlushRef.current = null;
  }, []);

  const answerRestartQuestion = useCallback(
    async (agreed: boolean) => {
      const id = demonstrationIdRef.current;
      if (!id || !restartQuestion || busyRef.current) return;
      if (!agreed) {
        keptLoginsRef.current.add(restartQuestion.credential_id);
        setRestartQuestion(null);
        setSensitiveField(null);
        await runControl(restartQuestion);
        return;
      }
      restartingRef.current = true;
      updateBusy(true);
      await flushRecording();
      if (demonstrationIdRef.current !== id) return;
      setRestart({});
      try {
        const result = await sendControl(
          { ...restartQuestion, restart_browser: "yes" },
          id,
        );
        if (demonstrationIdRef.current !== id) return;
        if (!result.browser_session_id) {
          // The browser had the address by now, so the login was filled instead.
          setRestartQuestion(null);
          updateBusy(false);
          return;
        }
        if (result.browser_session_id === browserSessionId) {
          keptLoginsRef.current.add(restartQuestion.credential_id);
          toast({
            title: "Couldn't restart the browser with this login's IP address",
            description: "This browser stays open, and you can go on.",
          });
        }
        // The old stream can still hold its last frame, which would say the same.
        setSensitiveField(null);
        updatePhase("stopped");
        setRestart({ browserSessionId: result.browser_session_id });
        adoptDebugSession(queryClient, workflowPermanentId);
      } catch (error) {
        if (demonstrationIdRef.current !== id) return;
        toast({
          title: "Couldn't restart the browser",
          description: getErrorDetail(error) ?? "Try again.",
          variant: "destructive",
        });
        updateBusy(false);
      }
    },
    [
      browserSessionId,
      flushRecording,
      restartQuestion,
      runControl,
      sendControl,
      updateBusy,
      updatePhase,
      workflowPermanentId,
    ],
  );

  // The server stores the file for this demonstration and queues the attach itself, so the
  // recorder never attaches a file the client merely names.
  const uploadToDemonstration = useCallback(
    async (file: File): Promise<string | null> => {
      const id = demonstrationIdRef.current;
      if (!id) throw new Error("No demonstration is active.");
      const client = await getClient(credentialGetter, "sans-api-v1");
      const formData = new FormData();
      formData.append("demonstration_id", id);
      formData.append("file", file);
      const response = await client.post<EmberDemonstrationControlResult>(
        `${EMBER_API_PREFIX}/demonstration/upload`,
        formData,
        { headers: { "Content-Type": "multipart/form-data" } },
      );
      return response.data.file_id ?? null;
    },
    [credentialGetter],
  );

  // null skips the requested file; the recorder still logs that the page asked for one.
  const chooseFile = useCallback(
    async (file: File | null) => {
      if (busyRef.current || awaitingFileOutcome) return;
      updateBusy(true);
      // Set before the request: the recorder's outcome frame can arrive before the response does.
      setAwaitingFileOutcome(true);
      try {
        if (!file) {
          await sendControl({ action: "upload_file" });
          return;
        }
        const fileId = await uploadToDemonstration(file);
        if (fileId) uploadedFileIdsRef.current.push(fileId);
      } catch (error) {
        setAwaitingFileOutcome(false);
        toast({
          title: "Could not upload the file",
          description: getErrorDetail(error) ?? "Please try again.",
          variant: "destructive",
        });
      } finally {
        updateBusy(false);
      }
    },
    [awaitingFileOutcome, sendControl, updateBusy, uploadToDemonstration],
  );

  const dismissSensitiveField = useCallback(() => {
    setSensitiveField(null);
  }, []);

  const done = useCallback(async () => {
    const id = demonstrationIdRef.current;
    if (!id || busyRef.current) return;
    updateBusy(true);
    try {
      if (phaseRef.current === "recording") {
        await flushRecording();
        const stopped = await sendControl({ action: "stop" }, id);
        const stream = streamControllerRef.current;
        streamControllerRef.current = null;
        // The stop flush can stream its last rows after the stop request returns.
        for (
          let waited = 0;
          waited < 20 &&
          actionsRef.current.length < (stopped?.action_count ?? 0);
          waited++
        ) {
          await new Promise((resolve) => setTimeout(resolve, 100));
        }
        stream?.abort();
        setSensitiveField(null);
        setFileRequest(null);
        updatePhase("stopped");
        setHasSkippedSensitiveField(false);
        if (stopped?.action_count === 0) {
          setActionCount(0);
          toast({ title: "No actions captured yet" });
          updateBusy(false);
          return;
        }
      }
      const recordedActions = actionsRef.current;
      // The send resolves only when the whole turn ends; the recording reads as finished from here.
      updatePhase("idle");
      const sent = await onDoneRef.current({
        demonstrationId: id,
        actions: recordedActions,
        files: filesRef.current,
      });
      if (sent) {
        clear();
      } else {
        updatePhase("stopped");
        updateBusy(false);
      }
    } catch (error) {
      const refused = isAxiosError(error) && error.response?.status === 501;
      toast({
        title: "Could not finish the demonstration",
        description: refused
          ? getErrorDetail(error)
          : error instanceof Error
            ? error.message
            : "Please try again.",
        variant: "destructive",
      });
      if (phaseRef.current === "idle") updatePhase("stopped");
      updateBusy(false);
    }
  }, [clear, flushRecording, sendControl, updateBusy, updatePhase]);

  // Discarded uploads were never sent with a message, so nothing else would delete them.
  const discardUploads = useCallback(() => {
    for (const fileId of uploadedFileIdsRef.current) {
      void deleteFileRef.current(fileId);
    }
  }, []);

  const cancel = useCallback(async (): Promise<boolean> => {
    const id = demonstrationIdRef.current;
    if (!id || busyRef.current) return false;
    updateBusy(true);
    try {
      await sendControl({ action: "cancel" }, id);
    } catch (error) {
      const status = isAxiosError(error) ? error.response?.status : undefined;
      if (status === 404 || status === 409) {
        discardUploads();
        clear();
        return true;
      }
      toast({
        title: "Could not discard the demonstration",
        description:
          error instanceof Error ? error.message : "Please try again.",
        variant: "destructive",
      });
      updateBusy(false);
      return false;
    }
    discardUploads();
    clear();
    return true;
  }, [clear, discardUploads, sendControl, updateBusy]);

  useEffect(() => {
    const previous = sessionRef.current;
    const sameWorkflow = previous.workflowPermanentId === workflowPermanentId;
    const id = demonstrationIdRef.current;
    if (sameWorkflow && id && restartingRef.current) {
      // Studio can show the new browser before or after the answer that names it.
      if (!restart?.browserSessionId || !browserSessionId) return;
      if (browserSessionId === restart.browserSessionId) {
        restartingRef.current = false;
        sessionRef.current = { workflowPermanentId, browserSessionId };
        void openStream(id);
        return;
      }
      if (browserSessionId === previous.browserSessionId) return;
      updateBusy(false);
    }
    if (sameWorkflow && id && browserSessionId === previous.browserSessionId)
      return;
    // A stream readiness gap reports a null session, so only a different real session is a restart.
    sessionRef.current = {
      workflowPermanentId,
      browserSessionId:
        browserSessionId ?? (sameWorkflow ? previous.browserSessionId : null),
    };
    const restarted =
      !!browserSessionId && browserSessionId !== previous.browserSessionId;
    if (
      sameWorkflow &&
      computerRef.current &&
      // A paused recording can still resume on the new browser.
      (streamControllerRef.current ? !macOffRef.current : id)
    ) {
      if (restarted) {
        setBrowserLost(true);
        setSensitiveField(null);
        setFileRequest(null);
        setAwaitingFileOutcome(false);
      }
      return;
    }
    // Done keeps the recording (phase idle, busy) until its send settles.
    if (sameWorkflow && id && phaseRef.current === "idle" && busyRef.current) {
      if (restarted) setBrowserRestarted(true);
      return;
    }
    if (sameWorkflow && id && phaseRef.current !== "idle") {
      // Early returns register no cleanup, and an aborted stream skips its busy reset once its ref is gone.
      const resuming =
        streamControllerRef.current !== null &&
        phaseRef.current !== "recording";
      streamControllerRef.current?.abort();
      streamControllerRef.current = null;
      if (resuming) updateBusy(false);
      setSensitiveField(null);
      if (!restarted) {
        updatePhase("stopped");
        return;
      }
      // The recording is bound to the old session: build or discard only.
      const wasRecording = phaseRef.current === "recording";
      setHasSkippedSensitiveField(false);
      setBrowserRestarted(true);
      updatePhase("stopped");
      if (wasRecording) {
        updateBusy(true);
        void sendControl({ action: "stop", stop_reason: "browser_gone" }, id)
          .catch(() => undefined)
          .finally(() => {
            if (demonstrationIdRef.current === id) updateBusy(false);
          });
      }
      return;
    }
    clear();
    if (!workflowPermanentId || !browserSessionId) return;
    const controller = new AbortController();
    void (async () => {
      try {
        const client = await getClient(credentialGetter, "sans-api-v1");
        const response = await client.get<EmberActiveDemonstration | null>(
          `${EMBER_API_PREFIX}/demonstration/active`,
          {
            params: {
              workflow_permanent_id: workflowPermanentId,
              browser_session_id: browserSessionId,
            },
            signal: controller.signal,
          },
        );
        setUnavailableReason(undefined);
        if (
          !response.data ||
          typeof response.data.demonstration_id !== "string" ||
          typeof response.data.action_count !== "number" ||
          (response.data.status !== "recording" &&
            response.data.status !== "stopping" &&
            response.data.status !== "stopped") ||
          controller.signal.aborted
        )
          return;
        updateDemonstrationId(response.data.demonstration_id);
        setActionCount(response.data.action_count);
        actionsRef.current = response.data.action_labels.map(
          (label, index) => ({
            seq: index + 1,
            label,
          }),
        );
        setActions(actionsRef.current);
        setCanFillCredentials(response.data.can_fill_credentials);
        setLimitReached(!response.data.can_resume);
        computerRef.current = response.data.computer === true;
        setInsertion(response.data.insertion ?? undefined);
        updatePhase("stopped");
      } catch (error) {
        if (isAxiosError(error) && error.response?.status === 501)
          setUnavailableReason(getErrorDetail(error));
      }
    })();
    return () => controller.abort();
  }, [
    browserSessionId,
    clear,
    credentialGetter,
    openStream,
    restart,
    sendControl,
    setInsertion,
    updateBusy,
    updateDemonstrationId,
    updatePhase,
    workflowPermanentId,
  ]);

  useEffect(
    () => () => {
      streamControllerRef.current?.abort();
    },
    [],
  );

  const sendControlRef = useRef(sendControl);
  sendControlRef.current = sendControl;
  useEffect(() => {
    if (phase !== "recording" || restarting || !macAvailable || !macWanted)
      return;
    if (!demonstrationId) return;
    const id = demonstrationId;
    let stopped = false;
    let sending = Promise.resolve();
    // Turning the Mac off and on again waits for the last recording's stop, which would otherwise stop the new one.
    const prior = (macFlushRef.current ?? Promise.resolve()).catch(
      () => undefined,
    );
    let polling: Promise<unknown> = prior;
    let warned = false;
    let discarded = false;
    let rejected = false;
    // Batches go one at a time so the server stores the steps in the order they happened.
    // A batch that failed for a passing reason is sent again ahead of the next one, so no step is lost or reordered.
    let unsent: EmberDemonstrationDesktopStep[] = [];
    let held: EmberDemonstrationDesktopStep[] = [];
    let lastSent = 0;
    const takeHeld = () => {
      const steps = held;
      held = [];
      lastSent = Date.now();
      return steps;
    };
    const warn = () => {
      if (warned || discarded) return;
      warned = true;
      toast({ title: "Some steps on this Mac were not recorded" });
    };
    const forward = (steps: EmberDemonstrationDesktopStep[], last = false) => {
      sending = sending.then(async () => {
        if (rejected) return;
        const queue = [...unsent, ...steps];
        unsent = [];
        const send = (batch: EmberDemonstrationDesktopStep[]) =>
          sendControlRef.current({ action: "desktop", steps: batch }, id);
        const statusOf = (error: unknown) =>
          isAxiosError(error) ? error.response?.status : undefined;
        for (let start = 0; start < queue.length; start += 100) {
          const batch = queue.slice(start, start + 100);
          // The last batch has no later upload to carry a gap, so it is tried again before it gives up.
          for (let attempt = 0; ; attempt++) {
            try {
              await send(batch);
              break;
            } catch (error) {
              const status = statusOf(error);
              if (status !== undefined && status < 500) {
                // A 4xx (ended, over budget, not allowed) will not pass on a retry, so forwarding stops here.
                rejected = true;
                warn();
                return;
              }
              if (!last) {
                unsent = queue.slice(start);
                return;
              }
              if (attempt < MAC_FINAL_RETRIES) {
                await new Promise((resolve) =>
                  window.setTimeout(resolve, 1000),
                );
                continue;
              }
              warn();
              const first = batch[0];
              if (first) {
                await send([
                  { ts: first.ts, action: "gap", app: "this Mac" },
                ]).catch(() => undefined);
              }
              return;
            }
          }
        }
      });
      return sending;
    };
    const end = () => {
      stopped = true;
      window.clearInterval(timer);
      finishMacRef.current = null;
    };
    const finish = () => {
      if (stopped) return sending;
      end();
      const flush = (async () => {
        await polling;
        const steps = await stopMacRecording().catch(() => []);
        setRecordsMac(false);
        return forward([...takeHeld(), ...steps], true);
      })();
      macFlushRef.current = flush;
      return flush;
    };
    finishMacRef.current = finish;
    const timer = window.setInterval(() => {
      if (stopped) return;
      polling = polling
        .then(takeMacSteps)
        // Uploads queue on their own; a slow request must not hold up draining the Mac, which stops if not polled.
        .then(({ steps, recording }) => {
          held.push(...steps);
          // A stop already under way sends what is held.
          if (stopped) return;
          if (recording) {
            if (
              Date.now() - lastSent >= MAC_STEPS_SEND_MS &&
              (held.length || unsent.length)
            ) {
              void forward(takeHeld());
            }
            return;
          }
          end();
          macFlushRef.current = forward(takeHeld(), true);
          setRecordsMac(false);
          setMacWanted(false);
          macOffRef.current = true;
          toast({ title: "Stopped recording this Mac" });
        })
        .catch(() => undefined);
    }, MAC_STEPS_POLL_MS);
    prior
      .then(() => {
        if (stopped) return Promise.reject(new MacStartCancelled());
        return startMacRecording();
      })
      .then(() => {
        if (!stopped) setRecordsMac(true);
      })
      .catch((error: unknown) => {
        if (error instanceof MacStartCancelled) return;
        end();
        setMacWanted(false);
        macOffRef.current = true;
        onMacStartFailedRef.current();
        toast({
          title: "Could not record this Mac",
          description: error instanceof Error ? error.message : undefined,
        });
      });
    // Done flushes through finishMacRef first, and so does turning the Mac off; leaving recording any other way ends
    // the demonstration, so the remaining steps have nowhere to go.
    return () => {
      if (stopped) return;
      end();
      discarded = true;
      setRecordsMac(false);
      void polling.then(stopMacRecording).catch(() => undefined);
    };
  }, [demonstrationId, macAvailable, macWanted, phase, restarting]);

  const setRecordMac = useCallback((on: boolean) => {
    macOffRef.current = !on;
    if (on) {
      setMacWanted(true);
      return;
    }
    const finishMac = finishMacRef.current;
    setMacWanted(false);
    void finishMac?.();
  }, []);

  return {
    demonstrationId,
    phase,
    actions,
    actionCount,
    // The login for it is already picked while the question is open, and the question ends with its field.
    sensitiveField: restartQuestion ? null : sensitiveField,
    restartQuestion: sensitiveField && !restarting ? restartQuestion : null,
    answerRestartQuestion,
    restarting,
    fileRequest,
    fileBusy: busy || awaitingFileOutcome,
    canFillCredentials,
    recordsMac,
    macAvailable,
    macWanted,
    setRecordMac,
    hasSkippedSensitiveField,
    limitReached,
    browserRestarted,
    browserLost,
    insertion,
    unavailableReason,
    busy,
    start,
    resume,
    navigate,
    addNote,
    fillCredential,
    chooseFile,
    dismissSensitiveField,
    done,
    cancel,
  };
}
