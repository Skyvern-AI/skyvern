// Held in memory only: an embed token is a bearer credential and must not reach storage or URLs.
let embedStreamToken: string | null = null;

export type EmbedPermission = "view" | "control";

export type EmbedTokenClaims = {
  browserSessionId: string;
  permission: EmbedPermission;
  parentOrigin: string;
  expiresAtMs: number;
};

export function getEmbedStreamToken(): string | null {
  return embedStreamToken;
}

export function setEmbedStreamToken(token: string | null): void {
  embedStreamToken = token;
}

function decodeBase64Url(segment: string): string {
  const base64 = segment.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  return atob(padded);
}

/**
 * Reads the claims the embed page needs to route the handshake. The signature is
 * not checked here; the server verifies the token on every stream connection.
 */
export function readEmbedTokenClaims(token: string): EmbedTokenClaims | null {
  const segments = token.split(".");
  if (segments.length !== 3 || !segments[1]) {
    return null;
  }
  try {
    const payload: unknown = JSON.parse(decodeBase64Url(segments[1]));
    if (typeof payload !== "object" || payload === null) {
      return null;
    }
    const { sid, perm, origin, exp, iat } = payload as Record<string, unknown>;
    if (
      typeof sid !== "string" ||
      (perm !== "view" && perm !== "control") ||
      typeof origin !== "string" ||
      typeof exp !== "number"
    ) {
      return null;
    }
    return {
      browserSessionId: sid,
      permission: perm,
      parentOrigin: origin,
      // Measured on this clock from the token's lifetime, so a viewer clock that is off does not shift it.
      expiresAtMs:
        typeof iat === "number" ? Date.now() + (exp - iat) * 1000 : exp * 1000,
    };
  } catch {
    return null;
  }
}
