import { cn } from "@/util/utils";
import { PEOPLE } from "./portraits";

type Props = {
  pictureKey: string;
  name: string;
  className?: string;
};

export function Portrait({ pictureKey, name, className }: Props) {
  const person = PEOPLE.find((person) => person.key === pictureKey);
  if (person) {
    return (
      <img
        src={person.image}
        alt=""
        className={cn("shrink-0 rounded-full object-cover", className)}
      />
    );
  }
  return (
    <span
      aria-hidden="true"
      className={cn(
        "flex shrink-0 items-center justify-center rounded-full bg-slate-elevation3",
        className,
      )}
    >
      {name.charAt(0).toUpperCase()}
    </span>
  );
}
