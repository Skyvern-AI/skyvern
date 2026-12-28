type BrowserReadinessInput = {
  requiresLiveBrowser?: boolean;
  isLiveBrowserReady?: boolean;
};

type EmberLiveBrowserReadyInput = {
  displayReady: boolean;
  hasBackendSession: boolean;
  headlessTurnDrainEnabled: boolean;
};

// The headless drain path posts a turn on the backend session id alone,
// decoupling turn-readiness from the live view's first-frame signal.
export function resolveEmberLiveBrowserReady({
  displayReady,
  hasBackendSession,
  headlessTurnDrainEnabled,
}: EmberLiveBrowserReadyInput): boolean {
  if (!headlessTurnDrainEnabled) {
    return displayReady;
  }
  return displayReady || hasBackendSession;
}

type BrowserPromptQueueInput = BrowserReadinessInput & {
  message?: string;
};

export function shouldWaitForLiveBrowser({
  requiresLiveBrowser = false,
  isLiveBrowserReady = false,
}: BrowserReadinessInput): boolean {
  return requiresLiveBrowser && !isLiveBrowserReady;
}

export function shouldQueuePromptForLiveBrowser({
  requiresLiveBrowser = false,
  isLiveBrowserReady = false,
  message = "",
}: BrowserPromptQueueInput): boolean {
  return (
    shouldWaitForLiveBrowser({ requiresLiveBrowser, isLiveBrowserReady }) &&
    message.trim().length > 0
  );
}
