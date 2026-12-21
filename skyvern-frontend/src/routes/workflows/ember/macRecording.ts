import type { EmberDemonstrationDesktopStep } from "./emberTypes";

// The Skyvern desktop app injects this handler into its own window; in a browser it is missing.
type DesktopHandler = { postMessage: (message: unknown) => Promise<unknown> };

function desktopHandler(): DesktopHandler | null {
  const webkit = (
    window as {
      webkit?: { messageHandlers?: { skyvernAssist?: DesktopHandler } };
    }
  ).webkit;
  return webkit?.messageHandlers?.skyvernAssist ?? null;
}

function canRecordMac(): boolean {
  return desktopHandler() !== null;
}

async function callDesktop<T>(action: string): Promise<T> {
  const handler = desktopHandler();
  if (!handler) throw new Error("Recording the Mac needs the Skyvern app");
  return (await handler.postMessage({ action })) as T;
}

type MacSteps = {
  steps?: EmberDemonstrationDesktopStep[];
  recording?: boolean;
};

async function startMacRecording(): Promise<void> {
  const result = await callDesktop<{ error?: string } | null>("startRecordMac");
  if (result?.error) throw new Error(result.error);
}

// recording turns false once the app ended the recording itself (its menu's Stop, a run, or a time limit).
async function takeMacSteps(): Promise<{
  steps: EmberDemonstrationDesktopStep[];
  recording: boolean;
}> {
  const result = await callDesktop<MacSteps>("recordMacSteps");
  return { steps: result.steps ?? [], recording: result.recording !== false };
}

async function stopMacRecording(): Promise<EmberDemonstrationDesktopStep[]> {
  return (await callDesktop<MacSteps>("stopRecordMac")).steps ?? [];
}

export { canRecordMac, startMacRecording, stopMacRecording, takeMacSteps };
