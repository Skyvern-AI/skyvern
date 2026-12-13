// Connect dialogs used to pre-fill an app's name, or "<app> <n>" for another account, so such a name was not typed
// by the person and says less than the address.
function isAppDefaultName(name: string, appNames: readonly string[]): boolean {
  const normalized = name.trim().toLowerCase();
  return appNames.some((appName) => {
    const app = appName.trim().toLowerCase();
    if (!app) return false;
    if (normalized === app) return true;
    return (
      normalized.startsWith(`${app} `) &&
      /^\d+$/.test(normalized.slice(app.length + 1))
    );
  });
}

// "Name (address)" for a typed name, else just the address.
export function accountLabel(
  name: string | null | undefined,
  email: string | null | undefined,
  appNames: readonly string[],
  fallback: string,
): string {
  const typedName = name && !isAppDefaultName(name, appNames) ? name : null;
  if (typedName && email && email !== typedName) {
    return `${typedName} (${email})`;
  }
  return typedName || email || name || fallback;
}
