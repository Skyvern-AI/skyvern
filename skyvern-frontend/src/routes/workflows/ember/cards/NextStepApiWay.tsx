import { fetchToCurl } from "fetch-to-curl";
import { useContext, useState } from "react";

import { copyApiCommand } from "@/components/copyApiCommand";
import { useApiCredentialStatus } from "@/hooks/useApiCredential";
import { useRuntimeCredential } from "@/hooks/useRuntimeCredential";
import { useOpenTriggers } from "@/routes/workflows/studio/useStudioPanes";
import CloudContext from "@/store/CloudContext";
import { useHasCapability, type NextStepWayProps } from "@/store/PageSlots";
import {
  generateApiCommands,
  getCopyableApiCredential,
  workflowRunApiCommandOptions,
} from "@/util/apiCommands";

import {
  inputName,
  inputNames,
  isHidden,
  joinWords,
  testedInputs,
} from "./nextStepInputs";
import {
  Act,
  Buttons,
  Explains,
  InlineLink,
  OnlyInLine,
  Press,
  Say,
} from "./nextStepParts";

function hiddenInCommand(hasKey: boolean, hidden: string[]) {
  const parts = hasKey ? ["Your API key"] : [];
  if (hidden.length) {
    const values = hidden.length === 1 ? "value" : "values";
    parts.push(`${hasKey ? "the" : "The"} ${values} for ${inputNames(hidden)}`);
  }
  if (!parts.length) return "";
  const subject = joinWords(parts);
  return parts.length > 1 || hidden.length > 1
    ? `${subject} are hidden here, but they're in the copy.`
    : `${subject} is hidden here, but it's in the copy.`;
}

// The server puts an input's default in the place of null and starts. A bare placeholder is no JSON, so the server
// refuses the command until the person has filled it in.
function commandBody(
  workflowPermanentId: string,
  values: Readonly<Record<string, unknown>>,
  missing: ReadonlyArray<string>,
): string {
  const parameters = [
    ...Object.entries(values).map(
      ([name, value]) => `${JSON.stringify(name)}:${JSON.stringify(value)}`,
    ),
    ...missing.map(
      (name) => `${JSON.stringify(name)}:<enter ${inputName(name)}>`,
    ),
  ];
  return `{"workflow_id":${JSON.stringify(workflowPermanentId)},"parameters":{${parameters.join(",")}}}`;
}

function KeyHint() {
  const isCloud = useContext(CloudContext);
  const canReadKeys = useHasCapability("api_key.list");
  if (!canReadKeys) return "Ask an admin of your organization for an API key.";
  return (
    <InlineLink to={isCloud ? "/settings/api-keys" : "/settings"}>
      Get your API key
    </InlineLink>
  );
}

function ApiCommand({ run, workflowPermanentId }: NextStepWayProps) {
  const { apiKey, isPending } = useApiCredentialStatus();
  const { expiresAt } = useRuntimeCredential();
  const key = getCopyableApiCredential(apiKey, expiresAt);
  const inputs = testedInputs(run);
  const hidden = inputs.parameters
    .filter((input) => input.key in inputs.values && isHidden(input))
    .map(({ key }) => key);
  const command = (copy: boolean) => ({
    ...workflowRunApiCommandOptions({}, copy ? key : null),
    body: commandBody(
      workflowPermanentId,
      copy
        ? inputs.values
        : {
            ...inputs.values,
            ...Object.fromEntries(hidden.map((name) => [name, "<your value>"])),
          },
      inputs.missing,
    ),
  });
  const preview = command(false);
  const shown =
    key || isPending ? fetchToCurl(preview) : generateApiCommands(preview).curl;
  const hint = isPending ? "" : hiddenInCommand(key !== null, hidden);
  return (
    <>
      <Say
        note={
          <>
            This command starts the agent.
            {inputs.missing.length
              ? ` It needs your value for ${inputNames(inputs.missing)} first.`
              : null}
            {hint ? ` ${hint}` : null}
            {!isPending && !key ? (
              <>
                {" "}
                <KeyHint />
              </>
            ) : null}
          </>
        }
      />
      <pre
        tabIndex={0}
        aria-label="Command that starts the agent"
        className="max-h-72 overflow-y-auto whitespace-pre-wrap rounded-md bg-slate-elevation4 px-2.5 py-2 font-mono text-xs leading-[17px] text-tertiary-foreground [overflow-wrap:anywhere] max-md:text-[13px]"
      >
        {shown}
      </pre>
      <Act
        busy={isPending}
        onClick={() => void copyApiCommand("cURL", () => command(true))}
      >
        Copy the command
      </Act>
    </>
  );
}

export function NextStepApiWay(props: NextStepWayProps) {
  const [chosen, setChosen] = useState(false);
  const triggers = useOpenTriggers();
  const canCreateTrigger = useHasCapability("event_trigger.create");
  const webhook = triggers.available && canCreateTrigger;
  function showCommand() {
    props.onChosen();
    setChosen(true);
  }

  if (chosen) return <ApiCommand {...props} />;
  if (props.mainLabel) {
    return <Act onClick={showCommand}>{props.mainLabel}</Act>;
  }
  return (
    <>
      <Explains>
        One API call starts the agent.
        {webhook ? " A webhook works too." : null}
      </Explains>
      <Buttons>
        <Press variant="outline" onClick={showCommand}>
          Get an API key
        </Press>
        {webhook ? (
          <OnlyInLine>
            <Press
              variant="outline"
              onClick={() => {
                props.onChosen();
                triggers.open(null);
              }}
            >
              Create a webhook
            </Press>
          </OnlyInLine>
        ) : null}
      </Buttons>
    </>
  );
}
