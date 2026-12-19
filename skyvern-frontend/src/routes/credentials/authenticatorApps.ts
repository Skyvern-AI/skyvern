import google from "@/assets/authenticators/google-authenticator.jpg";

export type AuthenticatorApp = {
  id: string;
  name: string;
  logo: string;
  schemes: readonly string[];
  secretNames: ReadonlySet<string>;
  step: string;
};

export const googleAuthenticator = {
  id: "google",
  name: "Google",
  logo: google,
};

type SetupCode = {
  app?: AuthenticatorApp;
  text: string;
  problem: boolean;
  next?: string;
};

const keyRead: SetupCode = { problem: false, text: "Key read from QR code" };

const unreadable: SetupCode = {
  problem: true,
  text: "Can't read this QR code",
  next: "Get the setup key from the website’s security settings.",
};

export function readSetupCode(
  value: string,
  readsAppCodes: boolean,
  apps: readonly AuthenticatorApp[],
): SetupCode | null {
  const raw = value.trim();
  if (!/^[a-z][a-z0-9+.-]*(?::|%3a)/i.test(raw)) return null;

  try {
    const decoded = decodeURIComponent(raw);
    const uri = raw.includes(":") ? raw : decoded;
    const url = new URL(uri);
    if (/^otpauth:\/\/totp\//i.test(uri)) {
      const secret = url.searchParams.get("secret")?.replace(/[ -]/g, "");
      return secret && /^[A-Z2-7]+=*$/i.test(secret) ? keyRead : unreadable;
    }

    const app = apps.find(({ schemes }) =>
      schemes.includes(url.protocol.slice(0, -1)),
    );
    if (!app || !uri.startsWith("//", url.protocol.length)) return unreadable;
    if (!url.hostname && !url.pathname && !url.search) return unreadable;

    let hasKey = false;
    url.searchParams.forEach((param, name) => {
      const normalized = name.toLowerCase().replace(/[^a-z0-9]/g, "");
      if (app.secretNames.has(normalized) && param.trim()) hasKey = true;
    });
    if (hasKey && readsAppCodes) {
      return { ...keyRead, app };
    }
    return {
      app,
      problem: true,
      text: hasKey ? "Needs the Enterprise plan" : "No key in this QR code",
      next: `On the ${app.name} setup page, pick ${app.step}.`,
    };
  } catch {
    return unreadable;
  }
}
