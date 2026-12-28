import { useCallback, useEffect, useRef, useState } from "react";

interface SpeechRecognitionResultItem {
  transcript: string;
}

interface SpeechRecognitionResultList {
  readonly length: number;
  [index: number]: {
    readonly length: number;
    [index: number]: SpeechRecognitionResultItem;
    isFinal: boolean;
  };
}

interface SpeechRecognitionEventLike extends Event {
  resultIndex: number;
  results: SpeechRecognitionResultList;
}

interface SpeechRecognitionErrorEventLike extends Event {
  error: string;
  message?: string;
}

interface SpeechRecognitionLike extends EventTarget {
  continuous: boolean;
  processLocally?: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
}

interface OnDeviceSpeechOptions {
  langs: string[];
  processLocally: boolean;
}

type SpeechRecognitionConstructor = {
  new (): SpeechRecognitionLike;
  available?: (options: OnDeviceSpeechOptions) => Promise<string>;
  install?: (options: OnDeviceSpeechOptions) => Promise<boolean>;
};

declare global {
  interface Window {
    SpeechRecognition?: SpeechRecognitionConstructor;
    webkitSpeechRecognition?: SpeechRecognitionConstructor;
  }
}

const HEARING_PULSE_MS = 400;
const MIN_RESTART_INTERVAL_MS = 300;
const MAX_RAPID_RESTARTS = 8;
const DEFAULT_AUDIO_MIME_TYPE = "audio/webm";
const ON_DEVICE_CHECK_TIMEOUT_MS = 1500;
const ON_DEVICE_INSTALL_TIMEOUT_MS = 120_000;

// Set after the browser's cloud speech service fails, so the next press of the microphone, which carries the
// user activation that install() needs, downloads the on-device language pack instead.
let onDeviceInstallRequested = false;
// "downloadable" or "downloading" means install() can still make on-device recognition work.
let lastOnDeviceStatus = "unavailable";
let onDeviceCheckTimeouts = 0;
// On-device recognition is used only after the cloud service failed and the user accepted the setup offer.
let preferOnDevice = false;
let onDeviceSessionFailed = false;

function getSpeechRecognitionConstructor():
  | SpeechRecognitionConstructor
  | undefined {
  if (typeof window === "undefined") {
    return undefined;
  }
  return window.SpeechRecognition ?? window.webkitSpeechRecognition;
}

export function isSpeechRecognitionSupported(): boolean {
  return getSpeechRecognitionConstructor() !== undefined;
}

function canInstallOnDeviceSpeech(): boolean {
  const ctor = getSpeechRecognitionConstructor();
  return (
    typeof ctor?.available === "function" && typeof ctor.install === "function"
  );
}

function withTimeout<T>(
  promise: Promise<T>,
  timeoutMs: number,
  fallback: T,
): Promise<T> {
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(fallback), timeoutMs);
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      () => {
        clearTimeout(timer);
        resolve(fallback);
      },
    );
  });
}

function canOfferOnDeviceInstall(): boolean {
  return (
    canInstallOnDeviceSpeech() &&
    !onDeviceSessionFailed &&
    (lastOnDeviceStatus === "available" ||
      lastOnDeviceStatus === "downloadable" ||
      lastOnDeviceStatus === "downloading")
  );
}

// Some Chromium builds expose these methods but never settle them, hence the timeouts.
function resolveOnDeviceSpeech(
  lang: string,
  install: boolean,
): Promise<boolean> {
  const ctor = getSpeechRecognitionConstructor();
  if (!ctor?.available || onDeviceSessionFailed) {
    return Promise.resolve(false);
  }
  const options = { langs: [lang], processLocally: true };
  try {
    if (install && ctor.install) {
      return withTimeout(
        ctor.install(options),
        ON_DEVICE_INSTALL_TIMEOUT_MS,
        false,
      ).then((installed) => {
        preferOnDevice = installed;
        if (installed) {
          onDeviceCheckTimeouts = 0;
        }
        return installed;
      });
    }
    if (onDeviceCheckTimeouts >= 2) {
      return Promise.resolve(false);
    }
    return withTimeout(
      ctor.available(options),
      ON_DEVICE_CHECK_TIMEOUT_MS,
      "timeout",
    ).then((status) => {
      if (status === "timeout") {
        onDeviceCheckTimeouts += 1;
        lastOnDeviceStatus = "unavailable";
        return false;
      }
      onDeviceCheckTimeouts = 0;
      lastOnDeviceStatus = status;
      return preferOnDevice && status === "available";
    });
  } catch {
    return Promise.resolve(false);
  }
}

function mergeTranscript(baseText: string, dictatedText: string): string {
  const base = baseText.trimEnd();
  const dictated = dictatedText.trim();
  if (!dictated) {
    return baseText;
  }
  if (!base) {
    return dictated;
  }
  return `${base} ${dictated}`;
}

function buildSessionTranscript(
  results: SpeechRecognitionResultList,
  resultIndex: number,
  finalizedChunks: Map<number, string>,
  startIndex = 0,
  // Leading text of a still-growing result that clearTranscript already took. When the engine revises that text
  // instead of appending to it, the same number of words is skipped, which can drop or repeat a word.
  consumedText: Map<number, string> = new Map(),
): {
  finalText: string;
  interimText: string;
} {
  const finalParts: string[] = [];

  for (let i = startIndex; i < resultIndex; i += 1) {
    const cached = finalizedChunks.get(i);
    if (cached) {
      finalParts.push(cached);
    }
  }

  const interimParts: string[] = [];
  for (let i = Math.max(resultIndex, startIndex); i < results.length; i += 1) {
    const result = results[i];
    if (!result) {
      continue;
    }
    const chunk = withoutConsumed(
      (result[0]?.transcript ?? "").trim(),
      consumedText.get(i),
    );
    if (!chunk) {
      continue;
    }
    if (result.isFinal) {
      finalParts.push(chunk);
      finalizedChunks.set(i, chunk);
    } else {
      interimParts.push(chunk);
    }
  }
  return {
    finalText: finalParts.join(" "),
    interimText: interimParts.join(" "),
  };
}

function withoutConsumed(heard: string, consumed: string | undefined): string {
  if (!consumed) return heard;
  // A prefix match also works for languages written without spaces between words.
  if (heard.startsWith(consumed)) return heard.slice(consumed.length).trim();
  return heard.split(/\s+/).slice(consumed.split(/\s+/).length).join(" ");
}

function recognitionLang(lang: string | undefined): string {
  return (
    lang ?? (typeof navigator !== "undefined" ? navigator.language : "en-US")
  );
}

function combineDictated(finalText: string, interimText: string): string {
  if (finalText && interimText) {
    return `${finalText} ${interimText}`;
  }
  return finalText || interimText;
}

function buildAudioBlob(chunks: Blob[], mimeType: string): Blob | null {
  return chunks.length > 0
    ? new Blob(chunks, { type: mimeType || DEFAULT_AUDIO_MIME_TYPE })
    : null;
}

export interface UseSpeechToTextOptions {
  /** Snapshot of textarea content when dictation starts. */
  getBaseText?: () => string;
  onTranscript: (text: string) => void;
  onError?: (message: string) => void;
  /** Non-error progress, such as downloading on-device speech recognition. */
  onNotice?: (message: string) => void;
  onAudioCaptured?: (audio: Blob) => void;
  lang?: string;
  /** When false, active recognition is stopped (e.g. panel closed). */
  enabled?: boolean;
}

export interface UseSpeechToTextResult {
  isSupported: boolean;
  isListening: boolean;
  /** Briefly true while interim speech is being recognized. */
  isHearingSpeech: boolean;
  start: () => void;
  /** Resolves with captured audio when available; callers may ignore it. */
  stop: () => Promise<Blob | null>;
  /** Stops immediately and drops any transcript and audio still in flight. */
  cancel: () => void;
  /** Keeps listening but forgets everything heard so far, so later results start from empty text. */
  clearTranscript: () => void;
  toggle: () => void;
  takeAudioBlob: () => Blob | null;
}

const ERROR_MESSAGES: Record<string, string> = {
  "not-allowed":
    "Microphone access was denied. Allow microphone permission and try again.",
  "service-not-allowed":
    "Microphone access was denied. Allow microphone permission and try again.",
  network:
    "Your browser could not reach its speech recognition service. Check your connection, VPN or firewall, or try another browser.",
  "audio-capture": "No microphone was found. Check your device and try again.",
  "language-not-supported":
    "Voice input does not support your browser language. Try another browser language.",
};

const NETWORK_ON_DEVICE_OFFER =
  "Your browser could not reach its speech recognition service. Press the microphone again to set up voice input that runs on this device.";
const ON_DEVICE_SESSION_FAILED =
  "Voice input on this device failed. Press the microphone again to use your browser's speech recognition service instead.";
const ON_DEVICE_UNAVAILABLE =
  "Voice input could not be set up on this device. Check your connection, VPN or firewall, or try another browser.";

function errorMessageForCode(error: string): string {
  return ERROR_MESSAGES[error] ?? "Voice input failed. Try again.";
}

function microphonePermissionErrorMessage(error: unknown): string {
  if (error instanceof DOMException) {
    if (error.name === "NotAllowedError" || error.name === "SecurityError") {
      return ERROR_MESSAGES["not-allowed"]!;
    }
    if (error.name === "NotFoundError") {
      return ERROR_MESSAGES["audio-capture"]!;
    }
  }
  return "Voice input failed to start. Try again.";
}

async function requestMicrophonePermission(): Promise<void> {
  if (
    typeof navigator === "undefined" ||
    !navigator.mediaDevices?.getUserMedia
  ) {
    return;
  }

  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  stream.getTracks().forEach((track) => track.stop());
}

export function useSpeechToText(
  options: UseSpeechToTextOptions,
): UseSpeechToTextResult {
  const {
    getBaseText,
    onTranscript,
    onError,
    onNotice,
    onAudioCaptured,
    lang,
    enabled = true,
  } = options;

  const isSupported = isSpeechRecognitionSupported();
  const [isListening, setIsListening] = useState(false);
  const [isHearingSpeech, setIsHearingSpeech] = useState(false);

  const recognitionRef = useRef<SpeechRecognitionLike | null>(null);
  const baseTextRef = useRef("");
  const isListeningRef = useRef(false);
  const shouldKeepListeningRef = useRef(false);
  const enabledRef = useRef(enabled);
  const finalizedChunksRef = useRef<Map<number, string>>(new Map());
  const startIndexRef = useRef(0);
  const consumedTextRef = useRef<Map<number, string>>(new Map());
  const latestResultsRef = useRef<SpeechRecognitionResultList | null>(null);
  const lastTranscriptRef = useRef("");
  const hearingTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const restartTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastStartAttemptAtRef = useRef(0);
  const rapidRestartCountRef = useRef(0);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);
  const latestAudioBlobRef = useRef<Blob | null>(null);
  const discardAudioRef = useRef(false);
  const isAudioStartingRef = useRef(false);
  const audioStopResolverRef = useRef<((blob: Blob | null) => void) | null>(
    null,
  );
  const isStartingRef = useRef(false);
  const startTokenRef = useRef(0);
  const dictatedFinalTextRef = useRef(false);

  const onTranscriptRef = useRef(onTranscript);
  const onErrorRef = useRef(onError);
  const onNoticeRef = useRef(onNotice);
  const onAudioCapturedRef = useRef(onAudioCaptured);
  const getBaseTextRef = useRef(getBaseText);

  useEffect(() => {
    onTranscriptRef.current = onTranscript;
    onErrorRef.current = onError;
    onNoticeRef.current = onNotice;
    onAudioCapturedRef.current = onAudioCaptured;
    getBaseTextRef.current = getBaseText;
  }, [onTranscript, onError, onNotice, onAudioCaptured, getBaseText]);

  useEffect(() => {
    enabledRef.current = enabled;
  }, [enabled]);

  const clearHearingSpeech = useCallback(() => {
    if (hearingTimeoutRef.current !== null) {
      clearTimeout(hearingTimeoutRef.current);
      hearingTimeoutRef.current = null;
    }
    setIsHearingSpeech(false);
  }, []);

  const markHearingSpeech = useCallback(() => {
    setIsHearingSpeech(true);
    if (hearingTimeoutRef.current !== null) {
      clearTimeout(hearingTimeoutRef.current);
    }
    hearingTimeoutRef.current = setTimeout(() => {
      setIsHearingSpeech(false);
      hearingTimeoutRef.current = null;
    }, HEARING_PULSE_MS);
  }, []);

  const clearRestartTimeout = useCallback(() => {
    if (restartTimeoutRef.current !== null) {
      clearTimeout(restartTimeoutRef.current);
      restartTimeoutRef.current = null;
    }
  }, []);

  const cleanupAudioStream = useCallback(() => {
    mediaStreamRef.current?.getTracks().forEach((track) => {
      track.stop();
    });
    mediaStreamRef.current = null;
  }, []);

  const resolveAudioStop = useCallback((blob: Blob | null) => {
    const resolver = audioStopResolverRef.current;
    audioStopResolverRef.current = null;
    resolver?.(blob);
  }, []);

  const finishAudioCapture = useCallback(
    (blob: Blob | null) => {
      mediaRecorderRef.current = null;
      cleanupAudioStream();
      // A cancelled capture finishes after cancel returns; its audio must not reach a later message.
      const discarded = discardAudioRef.current;
      discardAudioRef.current = false;
      if (blob && blob.size > 0 && !discarded) {
        latestAudioBlobRef.current = blob;
        onAudioCapturedRef.current?.(blob);
        resolveAudioStop(blob);
        return;
      }
      resolveAudioStop(null);
    },
    [cleanupAudioStream, resolveAudioStop],
  );

  const startAudioCapture = useCallback(() => {
    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices?.getUserMedia ||
      typeof MediaRecorder === "undefined"
    ) {
      return;
    }
    if (isAudioStartingRef.current || mediaRecorderRef.current) {
      return;
    }

    audioChunksRef.current = [];
    latestAudioBlobRef.current = null;
    isAudioStartingRef.current = true;

    navigator.mediaDevices
      .getUserMedia({ audio: true })
      .then((stream) => {
        isAudioStartingRef.current = false;
        if (!shouldKeepListeningRef.current) {
          stream.getTracks().forEach((track) => {
            track.stop();
          });
          return;
        }
        mediaStreamRef.current = stream;
        const recorder = new MediaRecorder(stream);
        mediaRecorderRef.current = recorder;
        recorder.ondataavailable = (event) => {
          if (event.data.size > 0) {
            audioChunksRef.current.push(event.data);
          }
        };
        recorder.onstop = () => {
          const blob = buildAudioBlob(
            audioChunksRef.current,
            recorder.mimeType,
          );
          audioChunksRef.current = [];
          finishAudioCapture(blob);
        };
        recorder.start();
      })
      .catch(() => {
        isAudioStartingRef.current = false;
        onErrorRef.current?.(
          "Audio recording failed to start. Check microphone permission and try again.",
        );
      });
  }, [finishAudioCapture]);

  const stopAudioCapture = useCallback((): Promise<Blob | null> => {
    const recorder = mediaRecorderRef.current;
    if (!recorder) {
      cleanupAudioStream();
      return Promise.resolve(null);
    }

    return new Promise((resolve) => {
      audioStopResolverRef.current = resolve;
      if (recorder.state === "inactive") {
        const blob = buildAudioBlob(audioChunksRef.current, recorder.mimeType);
        audioChunksRef.current = [];
        finishAudioCapture(blob);
        return;
      }
      try {
        recorder.stop();
      } catch {
        finishAudioCapture(null);
      }
    });
  }, [cleanupAudioStream, finishAudioCapture]);

  const teardownRecognition = useCallback(() => {
    clearRestartTimeout();
    const recognition = recognitionRef.current;
    if (!recognition) {
      return;
    }
    recognition.onresult = null;
    recognition.onerror = null;
    recognition.onend = null;
    try {
      recognition.abort();
    } catch {
      // ignore abort errors during cleanup
    }
    recognitionRef.current = null;
  }, [clearRestartTimeout]);

  const stop = useCallback(async () => {
    startTokenRef.current += 1;
    isStartingRef.current = false;
    shouldKeepListeningRef.current = false;
    isListeningRef.current = false;
    setIsListening(false);
    clearHearingSpeech();
    clearRestartTimeout();
    const recognition = recognitionRef.current;
    if (recognition) {
      try {
        recognition.stop();
      } catch {
        teardownRecognition();
      }
    }
    return await stopAudioCapture();
  }, [
    clearHearingSpeech,
    clearRestartTimeout,
    stopAudioCapture,
    teardownRecognition,
  ]);

  const cancel = useCallback(() => {
    startTokenRef.current += 1;
    isStartingRef.current = false;
    latestAudioBlobRef.current = null;
    if (mediaRecorderRef.current) discardAudioRef.current = true;
    shouldKeepListeningRef.current = false;
    isListeningRef.current = false;
    setIsListening(false);
    clearHearingSpeech();
    teardownRecognition();
    void stopAudioCapture();
  }, [clearHearingSpeech, stopAudioCapture, teardownRecognition]);

  const beginRecognition = useCallback(
    (processLocally: boolean) => {
      const SpeechRecognitionCtor = getSpeechRecognitionConstructor();
      if (
        !SpeechRecognitionCtor ||
        !enabledRef.current ||
        isListeningRef.current
      ) {
        return;
      }

      teardownRecognition();
      clearHearingSpeech();
      finalizedChunksRef.current.clear();
      startIndexRef.current = 0;
      consumedTextRef.current.clear();
      latestResultsRef.current = null;
      rapidRestartCountRef.current = 0;
      startAudioCapture();

      baseTextRef.current = getBaseTextRef.current?.() ?? "";
      lastTranscriptRef.current = baseTextRef.current;
      dictatedFinalTextRef.current = false;

      const recognition = new SpeechRecognitionCtor();
      recognition.continuous = true;
      recognition.interimResults = true;
      recognition.lang = recognitionLang(lang);
      if (processLocally) {
        recognition.processLocally = true;
      }

      recognition.onresult = (event: SpeechRecognitionEventLike) => {
        latestResultsRef.current = event.results;
        const { finalText, interimText } = buildSessionTranscript(
          event.results,
          event.resultIndex,
          finalizedChunksRef.current,
          startIndexRef.current,
          consumedTextRef.current,
        );
        const dictated = combineDictated(finalText, interimText);
        lastTranscriptRef.current = mergeTranscript(
          baseTextRef.current,
          dictated,
        );
        onTranscriptRef.current(lastTranscriptRef.current);
        rapidRestartCountRef.current = 0;
        if (finalText) {
          dictatedFinalTextRef.current = true;
        }
        if (!processLocally) {
          onDeviceInstallRequested = false;
          onDeviceSessionFailed = false;
        }
        if (interimText) {
          markHearingSpeech();
        }
      };

      recognition.onerror = (event: SpeechRecognitionErrorEventLike) => {
        if (event.error === "aborted") {
          return;
        }
        if (event.error === "no-speech" && shouldKeepListeningRef.current) {
          return;
        }
        const stoppedByUser = !shouldKeepListeningRef.current;
        shouldKeepListeningRef.current = false;
        isListeningRef.current = false;
        setIsListening(false);
        clearHearingSpeech();
        const microphoneProblem =
          event.error === "not-allowed" ||
          event.error === "service-not-allowed" ||
          event.error === "audio-capture";
        if (
          event.error === "network" &&
          !processLocally &&
          !stoppedByUser &&
          !dictatedFinalTextRef.current &&
          canOfferOnDeviceInstall()
        ) {
          onDeviceInstallRequested = true;
          onErrorRef.current?.(NETWORK_ON_DEVICE_OFFER);
        } else if (
          processLocally &&
          !microphoneProblem &&
          !stoppedByUser &&
          event.error !== "no-speech"
        ) {
          onDeviceSessionFailed = true;
          preferOnDevice = false;
          onErrorRef.current?.(ON_DEVICE_SESSION_FAILED);
        } else {
          onErrorRef.current?.(errorMessageForCode(event.error));
        }
        teardownRecognition();
        // stop() already owns the recorder when the user ended dictation; otherwise the microphone stays on.
        if (!stoppedByUser) {
          releaseMicrophone();
        }
      };

      // A clip with no recognized text would otherwise ride along with the next typed message.
      const releaseMicrophone = () => {
        if (!dictatedFinalTextRef.current && mediaRecorderRef.current) {
          discardAudioRef.current = true;
        }
        void stopAudioCapture();
      };

      const attemptAutoRestart = (): boolean => {
        if (
          !shouldKeepListeningRef.current ||
          recognitionRef.current !== recognition
        ) {
          return false;
        }

        rapidRestartCountRef.current += 1;
        if (rapidRestartCountRef.current > MAX_RAPID_RESTARTS) {
          shouldKeepListeningRef.current = false;
          isListeningRef.current = false;
          setIsListening(false);
          clearHearingSpeech();
          recognitionRef.current = null;
          releaseMicrophone();
          onErrorRef.current?.(
            "Voice input stopped after repeated failures. Try again.",
          );
          return false;
        }

        try {
          lastStartAttemptAtRef.current = Date.now();
          // A restarted session numbers its results from zero again, so what was heard
          // before becomes the base text instead of colliding with the new indices.
          baseTextRef.current = lastTranscriptRef.current;
          finalizedChunksRef.current.clear();
          startIndexRef.current = 0;
          consumedTextRef.current.clear();
          latestResultsRef.current = null;
          recognition.start();
          return true;
        } catch {
          shouldKeepListeningRef.current = false;
          isListeningRef.current = false;
          setIsListening(false);
          clearHearingSpeech();
          recognitionRef.current = null;
          releaseMicrophone();
          return false;
        }
      };

      recognition.onend = () => {
        if (
          shouldKeepListeningRef.current &&
          recognitionRef.current === recognition
        ) {
          const elapsed = Date.now() - lastStartAttemptAtRef.current;
          if (elapsed < MIN_RESTART_INTERVAL_MS) {
            clearRestartTimeout();
            restartTimeoutRef.current = setTimeout(() => {
              restartTimeoutRef.current = null;
              attemptAutoRestart();
            }, MIN_RESTART_INTERVAL_MS - elapsed);
            return;
          }

          if (attemptAutoRestart()) {
            return;
          }
        }

        isListeningRef.current = false;
        setIsListening(false);
        clearHearingSpeech();
        recognitionRef.current = null;
      };

      recognitionRef.current = recognition;

      try {
        lastStartAttemptAtRef.current = Date.now();
        recognition.start();
        shouldKeepListeningRef.current = true;
        isListeningRef.current = true;
        setIsListening(true);
      } catch {
        shouldKeepListeningRef.current = false;
        isListeningRef.current = false;
        setIsListening(false);
        clearHearingSpeech();
        teardownRecognition();
        void stopAudioCapture();
        if (processLocally) {
          onDeviceSessionFailed = true;
          preferOnDevice = false;
          onErrorRef.current?.(ON_DEVICE_SESSION_FAILED);
        } else {
          onErrorRef.current?.("Voice input failed to start. Try again.");
        }
      }
    },
    [
      clearHearingSpeech,
      clearRestartTimeout,
      lang,
      markHearingSpeech,
      startAudioCapture,
      stopAudioCapture,
      teardownRecognition,
    ],
  );

  const start = useCallback(() => {
    if (
      !isSupported ||
      !enabledRef.current ||
      isListeningRef.current ||
      isStartingRef.current
    ) {
      return;
    }

    isStartingRef.current = true;
    const startToken = ++startTokenRef.current;
    const installOnDevice = onDeviceInstallRequested;
    if (installOnDevice) {
      onNoticeRef.current?.(
        "Setting up voice input on this device. This can take a minute the first time.",
      );
    }
    // Called before any await: install() needs the user activation of this press.
    const onDevicePromise = resolveOnDeviceSpeech(
      recognitionLang(lang),
      installOnDevice,
    );

    void (async () => {
      try {
        await requestMicrophonePermission();
        const processLocally = await onDevicePromise;

        if (
          startToken !== startTokenRef.current ||
          !enabledRef.current ||
          isListeningRef.current
        ) {
          return;
        }

        if (installOnDevice) {
          onDeviceInstallRequested = false;
          lastOnDeviceStatus = processLocally ? "available" : "unavailable";
          if (!processLocally) {
            onErrorRef.current?.(ON_DEVICE_UNAVAILABLE);
            return;
          }
        }

        beginRecognition(processLocally);
      } catch (error) {
        onErrorRef.current?.(microphonePermissionErrorMessage(error));
      } finally {
        if (startToken === startTokenRef.current) {
          isStartingRef.current = false;
        }
      }
    })();
  }, [beginRecognition, isSupported, lang]);

  const toggle = useCallback(() => {
    if (isListeningRef.current) {
      void stop();
    } else if (isStartingRef.current) {
      // A press during setup (up to minutes while install() runs) cancels it instead of being ignored.
      startTokenRef.current += 1;
      isStartingRef.current = false;
    } else {
      start();
    }
  }, [start, stop]);

  useEffect(() => {
    if (!enabled && isListeningRef.current) {
      void stop();
    }
  }, [enabled, stop]);

  useEffect(() => {
    return () => {
      startTokenRef.current += 1;
      isStartingRef.current = false;
      shouldKeepListeningRef.current = false;
      isListeningRef.current = false;
      clearHearingSpeech();
      teardownRecognition();
      void stopAudioCapture();
    };
  }, [clearHearingSpeech, stopAudioCapture, teardownRecognition]);

  const clearTranscript = useCallback(() => {
    baseTextRef.current = "";
    lastTranscriptRef.current = "";
    finalizedChunksRef.current.clear();
    const results = latestResultsRef.current;
    if (!results) return;
    let firstInterim = results.length;
    for (let i = startIndexRef.current; i < results.length; i += 1) {
      const result = results[i];
      if (result && !result.isFinal) {
        firstInterim = Math.min(firstInterim, i);
        const heard = (result[0]?.transcript ?? "").trim();
        consumedTextRef.current.set(i, heard);
      }
    }
    startIndexRef.current = firstInterim;
  }, []);

  const takeAudioBlob = useCallback(() => {
    const blob = latestAudioBlobRef.current;
    latestAudioBlobRef.current = null;
    return blob;
  }, []);

  return {
    isSupported,
    isListening,
    isHearingSpeech,
    start,
    stop,
    cancel,
    toggle,
    clearTranscript,
    takeAudioBlob,
  };
}
