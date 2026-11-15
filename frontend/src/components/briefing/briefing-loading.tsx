import type { BriefingProgress } from "@/types/briefing";

import { BriefingProgressView } from "./briefing-progress";

export function BriefingLoading({
  notice,
  progress,
}: {
  notice?: string | null;
  progress?: BriefingProgress | null;
}) {
  return (
    <div className="flex flex-col gap-4">
      {notice ? (
        <p
          role="status"
          className="clay-surface-butter p-3 text-sm text-ink/80"
        >
          {notice}
        </p>
      ) : null}

      <BriefingProgressView progress={progress} />
    </div>
  );
}
