const START_PATHS = [
  /^(\/api)?\/v1\/triggers\/[^/]+\/[^/]+/,
  /^(\/api)?\/v1\/run\/(agents|workflows|tasks)(\/|$)/,
  /^(\/api)?\/v1\/webhook\/trigger\/[^/]+/,
  /^(\/api)?\/v1\/(agents|workflows)\/[^/]+\/run\/?$/,
];

// True for an address that starts an agent or task, which a run's webhook callback can't do:
// the callback carries neither a trigger's signature nor an API key.
export function isSkyvernStartUrl(url: string, apiBaseUrl: string): boolean {
  try {
    const { host, pathname } = new URL(url.trim());
    const apiHost = new URL(apiBaseUrl, window.location.origin).host;
    return (
      (host === apiHost || host === "api.skyvern.com") &&
      START_PATHS.some((path) => path.test(pathname))
    );
  } catch {
    return false;
  }
}
