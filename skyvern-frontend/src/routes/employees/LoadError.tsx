import { Button } from "@/components/ui/button";

type Props = {
  onRetry: () => void;
};

export function LoadError({ onRetry }: Props) {
  return (
    <div className="flex min-h-[calc(100dvh-7.5rem)] flex-col items-center justify-center gap-3">
      <p className="text-muted-foreground">This page didn't load.</p>
      <Button
        variant="outline"
        className="max-md:h-11"
        onClick={() => onRetry()}
      >
        Try again
      </Button>
    </div>
  );
}
