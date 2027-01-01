import { useQuery } from "@tanstack/react-query";

import { getClient } from "@/api/AxiosClient";
import { RowActionsKebab } from "@/components/RowActions";
import { PhoneCard, PhoneList } from "@/components/phone/PhoneList";
import { Button } from "@/components/ui/button";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useIsBelowMd } from "@/hooks/useIsBelowMd";
import { embedFrame, embedQueryKey, type BrowserEmbed } from "./browserEmbeds";
import { copyRowAction } from "./copyRowAction";

export function BrowserEmbedRows({
  onEdit,
  onTurnOff,
}: {
  onEdit: (embed: BrowserEmbed) => void;
  onTurnOff: (embed: BrowserEmbed) => void;
}) {
  const credentials = useCredentialGetter();
  const phone = useIsBelowMd();
  const { data } = useQuery({
    queryKey: embedQueryKey,
    queryFn: async () => {
      const client = await getClient(credentials, "sans-api-v1");
      return (await client.get<BrowserEmbed[]>("/browser_embeds")).data;
    },
  });
  if (!data?.length) return null;
  const rows = data.map((embed) => {
    const { browser_embed_id: id, parent_origin: address } = embed;
    const place = `Embedded in ${new URL(address).host}`;
    const copy = copyRowAction("Copy line", embedFrame(id).line);
    const edit = () => onEdit(embed);
    const turnOff = () => onTurnOff(embed);
    return phone ? (
      <PhoneCard
        key={id}
        title={place}
        className="[&>div]:pl-0"
        trailing={
          <RowActionsKebab
            className="!-mt-2.5"
            ariaLabel={`Actions for ${address}`}
            items={[
              copy,
              { kind: "item", label: "Edit", onSelect: edit },
              {
                kind: "item",
                label: "Turn off",
                destructive: true,
                onSelect: turnOff,
              },
            ]}
          />
        }
      />
    ) : (
      <div key={id} className="flex items-center gap-3 px-4 py-2 text-sm">
        <span className="flex-1 truncate" title={place}>
          {place}
        </span>
        <Button size="sm" variant="secondary" onClick={copy.onSelect}>
          Copy line
        </Button>
        <Button size="sm" variant="ghost" onClick={edit}>
          Edit
        </Button>
        <Button
          size="sm"
          variant="ghost"
          className="text-destructive-text"
          onClick={turnOff}
        >
          Turn off
        </Button>
      </div>
    );
  });
  return phone ? (
    <PhoneList>{rows}</PhoneList>
  ) : (
    <div className="divide-y rounded-md border">{rows}</div>
  );
}
