import { cn } from "@/util/utils";

export function SkillToken({
  name,
  id,
  title,
  className,
}: {
  name: string;
  id?: string;
  title?: string;
  className?: string;
}) {
  return (
    <span
      id={id}
      title={title ?? `Skill: ${name}`}
      className={cn(
        "inline-block max-w-[min(240px,100%)] truncate rounded bg-blue-500/15 px-1 align-bottom font-mono text-blue-600 dark:text-blue-300",
        className,
      )}
    >
      <span className="sr-only">Skill </span>/{name}
    </span>
  );
}
