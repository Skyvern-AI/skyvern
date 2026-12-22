import { fetchToCurl } from "fetch-to-curl";

export interface ApiCommandOptions {
  method: string;
  url: string;
  headers?: Record<string, string>;
  body?: unknown;
}

const API_KEY_PLACEHOLDER = "<your-api-key>";
const API_KEY_INSTRUCTION = `# Replace ${API_KEY_PLACEHOLDER} with a durable API key before running.`;

function getCopyableApiCredential(
  apiCredential: string | null,
  runtimeCredentialExpiresAt: number | null,
): string | null {
  return runtimeCredentialExpiresAt === null ? apiCredential : null;
}

function quotePowerShellString(value: string): string {
  // PowerShell also treats typographic single quotes as delimiters.
  return `'${value.replace(/['\u2018\u2019\u201A\u201B]/g, "$&$&")}'`;
}

function generateApiCommands(options: ApiCommandOptions): {
  curl: string;
  powershell: string;
} {
  const usesApiKeyPlaceholder = Object.values(options.headers ?? {}).includes(
    API_KEY_PLACEHOLDER,
  );
  const curl = `${usesApiKeyPlaceholder ? `${API_KEY_INSTRUCTION}\n` : ""}${fetchToCurl(options)}`;

  const headerLines = Object.entries(options.headers ?? {})
    .map(
      ([k, v]) =>
        `    ${quotePowerShellString(k)} = ${quotePowerShellString(v)}`,
    )
    .join("\n");

  let bodySection = "";
  if (typeof options.body !== "undefined") {
    bodySection = `\n  Body    = ${quotePowerShellString(JSON.stringify(options.body, null, 2))}`;
  }

  const powershell = `${usesApiKeyPlaceholder ? `${API_KEY_INSTRUCTION}\n` : ""}$Params = @{\n  Uri     = ${quotePowerShellString(options.url)}\n  Method  = ${quotePowerShellString(options.method.toUpperCase())}\n  Headers = @{\n${headerLines}\n  }${bodySection}\n}\nInvoke-RestMethod @Params`;

  return { curl, powershell };
}

function describeCopiedCommand(kind: string): string {
  return `The ${kind} command has been copied to your clipboard.`;
}

export {
  API_KEY_PLACEHOLDER,
  generateApiCommands,
  describeCopiedCommand,
  getCopyableApiCredential,
};
