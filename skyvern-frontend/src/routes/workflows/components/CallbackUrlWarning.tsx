import { usePageSlots } from "@/store/PageSlots";
import { apiBaseUrl } from "@/util/env";
import { isSkyvernStartUrl } from "@/util/skyvernStartUrl";

type Props = Readonly<{
  url: string | null | undefined;
  // Set where the "Start another agent" list sits right above the field.
  followersAbove?: boolean;
}>;

export function CallbackUrlWarning({ url, followersAbove }: Props) {
  const { workflowFollowers } = usePageSlots();
  if (!url || !isSkyvernStartUrl(url, apiBaseUrl)) return null;
  const instead = !workflowFollowers
    ? "add an Agent Trigger block as the last step."
    : followersAbove
      ? 'add it under "Start another agent" above.'
      : 'open that agent and add the trigger "Another agent finishes".';
  return (
    <p role="alert" className="text-left text-xs text-warning">
      This address starts a Skyvern agent, but a callback can't start one. To
      run another agent after this one, {instead}
    </p>
  );
}
