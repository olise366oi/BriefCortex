"use client";

import { useEffect, useState } from "react";

import type {
  BriefingProgress,
  BriefingProgressArtifact,
  BriefingProgressStage,
  BriefingProgressStats,
} from "@/types/briefing";

const WRITE_PATH: BriefingProgressStage[] = [
  "queued",
  "identifying",
  "gathering",
  "structuring",
  "writing_findings",
  "writing_analysis",
  "writing_recommendation",
];

const REUSE_PATH: BriefingProgressStage[] = [
  "queued",
  "identifying",
  "gathering",
  "structuring",
  "reusing",
];

const STAGE_LABELS: Record<BriefingProgressStage, string> = {
  queued: "Waiting to start",
  identifying: "Identifying the company",
  gathering: "Gathering coverage",
  structuring: "Structuring evidence",
  reusing: "Reusing a matching brief",
  writing_findings: "Writing findings",
  writing_analysis: "Writing analysis",
  writing_recommendation: "Writing recommendation",
};

function pathFor(stage: BriefingProgressStage): BriefingProgressStage[] {
  return stage === "reusing" ? REUSE_PATH : WRITE_PATH;
}

function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (minutes === 0) return `${seconds}s`;
  return `${minutes}m ${seconds.toString().padStart(2, "0")}s`;
}

function hostOf(url: string): string {
  try {
    const host = new URL(url).hostname.replace(/^www\./, "");
    return host || url;
  } catch {
    return url;
  }
}

function formatStats(stats: BriefingProgressStats | null | undefined): string | null {
  if (!stats) return null;
  const bits: string[] = [];
  if (stats.round != null) bits.push(`round ${stats.round}`);
  if (stats.urls != null) bits.push(`${stats.urls} urls`);
  if (stats.facts != null) bits.push(`${stats.facts} facts`);
  return bits.length ? bits.join(" · ") : null;
}

function ArtifactBody({ artifact }: { artifact: BriefingProgressArtifact }) {
  if (artifact.kind === "fact" && artifact.text) {
    return (
      <div className="flex flex-col gap-1 min-w-0">
        <p className="text-sm text-ink/80 leading-snug break-words">
          “{artifact.text}”
        </p>
        {artifact.url ? (
          <a
            href={artifact.url}
            target="_blank"
            rel="noreferrer"
            className="text-xs text-sky-700/80 hover:underline truncate"
          >
            {hostOf(artifact.url)}
          </a>
        ) : null}
      </div>
    );
  }

  if (artifact.kind === "url" && artifact.url) {
    return (
      <div className="flex flex-col gap-0.5 min-w-0">
        {artifact.title ? (
          <p className="text-sm text-ink/80 leading-snug break-words">
            {artifact.title}
          </p>
        ) : null}
        <a
          href={artifact.url}
          target="_blank"
          rel="noreferrer"
          className="text-xs text-sky-700/80 hover:underline break-all"
        >
          {artifact.url}
        </a>
      </div>
    );
  }

  if (artifact.kind === "query" && artifact.text) {
    return (
      <p className="text-sm text-ink/80 leading-snug break-words">
        Searching “{artifact.text}”
      </p>
    );
  }

  return null;
}

export function BriefingProgressView({
  progress,
}: {
  progress: BriefingProgress | null | undefined;
}) {
  const [elapsedMs, setElapsedMs] = useState(0);

  useEffect(() => {
    const startedAt = Date.now();
    setElapsedMs(0);
    const timer = window.setInterval(() => {
      setElapsedMs(Date.now() - startedAt);
    }, 1000);
    return () => window.clearInterval(timer);
  }, []);

  const stage = progress?.stage ?? "queued";
  const path = pathFor(stage);
  const activeIndex = Math.max(0, path.indexOf(stage));
  const completed = path.slice(0, activeIndex);
  const label = progress?.label ?? STAGE_LABELS[stage];
  const headline =
    progress?.headline ||
    progress?.detail ||
    "Working…";
  const artifact = progress?.artifact ?? null;
  const statsLine = formatStats(progress?.stats);

  return (
    <div className="flex flex-col gap-3">
      {completed.length > 0 ? (
        <ul className="flex flex-col gap-1.5" aria-label="Completed steps">
          {completed.map((done) => (
            <li
              key={done}
              className="progress-step-done flex items-center gap-2.5 px-1 text-sm text-ink/55"
            >
              <span className="progress-tick" aria-hidden="true">
                ✓
              </span>
              <span>{STAGE_LABELS[done]}</span>
            </li>
          ))}
        </ul>
      ) : null}

      <div
        className="clay-surface-sky progress-step-active px-4 py-3.5 flex items-start gap-3"
        role="status"
        aria-live="polite"
        aria-atomic="true"
      >
        <span className="progress-spinner mt-0.5" aria-hidden="true" />
        <div className="min-w-0 flex-1 flex flex-col gap-1.5">
          <div className="flex items-baseline justify-between gap-3">
            <p className="font-semibold text-ink text-[15px] leading-snug">
              {label}
            </p>
            <span className="shrink-0 text-xs tabular-nums text-ink/50">
              {formatElapsed(elapsedMs)}
            </span>
          </div>

          <p className="text-sm font-medium text-ink/70 leading-snug">
            {headline}
          </p>

          {artifact ? <ArtifactBody artifact={artifact} /> : null}

          {!artifact && progress?.detail && progress.detail !== headline ? (
            <p className="text-sm text-ink/60 leading-snug break-words">
              {progress.detail}
            </p>
          ) : null}

          {statsLine ? (
            <p className="text-xs text-ink/45 tabular-nums">{statsLine}</p>
          ) : null}
        </div>
      </div>
    </div>
  );
}
