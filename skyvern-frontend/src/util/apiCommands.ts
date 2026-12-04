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

function toPowershellHashtable(value: unknown, indent = 0): string {
  const indentation = "  ".repeat(indent);
  if (value === null) {
    return `${indentation}$null`;
  }
  if (typeof value === "string") {
    return `${indentation}"${value}"`;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return `${indentation}${value}`;
  }
  if (Array.isArray(value)) {
    const items = value
      .map((item) => toPowershellHashtable(item, indent + 1))
      .join("\n");
    return `${indentation}@(\n${items}\n${indentation})`;
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>)
      .map(([k, v]) => {
        const formatted =
          typeof v === "object" && v !== null
            ? `@{\n${toPowershellHashtable(v, indent + 1)}\n${indentation}}`
            : toPowershellHashtable(v, 0).trim();
        return `${indentation}"${k}" = ${formatted}`;
      })
      .join("\n");
    return entries;
  }
  return `${indentation}"${String(value)}"`;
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
    .map(([k, v]) => `    "${k}" = "${v}"`)
    .join("\n");

  let bodySection = "";
  if (typeof options.body !== "undefined") {
    const bodyLines = toPowershellHashtable(options.body, 2);
    bodySection = `\n  Body    = (ConvertTo-Json @{\n${bodyLines}\n  })`;
  }

  const powershell = `${usesApiKeyPlaceholder ? `${API_KEY_INSTRUCTION}\n` : ""}$Params = @{\n  Uri     = "${options.url}"\n  Method  = "${options.method.toUpperCase()}"\n  Headers = @{\n${headerLines}\n  }${bodySection}\n}\nInvoke-RestMethod @Params`;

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
