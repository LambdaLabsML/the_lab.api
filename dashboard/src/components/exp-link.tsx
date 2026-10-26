/**
 * ExpLink — THE shared way to render an experiment reference ("exp/129.6").
 * Accent-colored mono link with the canonical experiment hover card
 * (experimentTipContent) and click-through to the shared details inspector.
 * Links in conversations preserve the current view. Self-hydrates from the label, so call sites need no
 * data plumbing — dropping this into a view adds the tooltip for free.
 */
import { Tooltip, experimentTipContent } from "./ui";
import { allExperiments, allIdeas } from "../state/signals";
import { selectedMetric } from "../state/settings";
import { fmtMetricName } from "../lib/format";
import { navigateSection } from "../state/navigation";
import { navigateToIdea } from "../lib/navigate";
import { useRef, useState } from "preact/hooks";
import type { Experiment } from "../lib/types";

/** "129.6" → 129 (idea id prefix of an experiment label). */
function ideaFromLabel(label: string): number | null {
  const m = label.match(/^(\d+)\./);
  return m ? Number(m[1]) : null;
}

export function ExpLink({ label, ideaId, class: cls, preserveView = false }: {
  label: string;
  ideaId?: number | null;
  class?: string;
  preserveView?: boolean;
}) {
  const [detail, setDetail] = useState<{ label: string; value: Experiment } | null>(null);
  const pending = useRef(false);
  const exp = allExperiments.value.find((e) => String(e.label ?? e.id) === label)
    ?? (detail?.label === label ? detail.value : undefined);
  const hydrate = async () => {
    if (exp || pending.current) return;
    pending.current = true;
    try {
      const response = await fetch(`/api/v1/experiments/${encodeURIComponent(label)}`, { headers: { "X-The-Lab-Source": "dashboard" } });
      if (response.ok) setDetail({ label, value: await response.json() });
    } catch { /* The label still opens its inspector if a preview fails. */ }
    finally { pending.current = false; }
  };
  const idea = ideaId ?? exp?.idea_id ?? ideaFromLabel(label);
  const metric = selectedMetric.value;
  const score = metric ? exp?.metrics?.[metric] : undefined;

  const tip = experimentTipContent({
    label,
    ideaId: idea ?? 0,
    ideaTitle: idea != null ? allIdeas.value[idea]?.description?.split("\n")[0] : undefined,
    status: exp ? (exp._running ? "running" : exp.status) : undefined,
    statusMsg: exp?.status_msg,
    metricName: metric ? fmtMetricName(metric) : undefined,
    value: typeof score === "number" && isFinite(score) ? score : null,
    running: !!exp?._running,
  });

  return (
    <Tooltip content={tip} ideaId={idea ?? undefined}>
      <button
        type="button"
        data-experiment-label={label}
        data-idea-id={idea}
        class={`exp-link${cls ? ` ${cls}` : ""}`}
        onMouseEnter={hydrate}
        onFocus={hydrate}
        onClick={(e) => {
          e.stopPropagation();
          if (idea != null) {
            const inConversation = preserveView || !!e.currentTarget.closest(".message-threads");
            if (!inConversation) navigateSection("review");
            navigateToIdea(idea, label, { scrollGraph: !inConversation });
          }
        }}
      >
        exp/{label}
      </button>
    </Tooltip>
  );
}
