"use client";

import { useId } from "react";
import { Checkbox, TagInput } from "@/components/ui/controls";
import { ALL_SKILL_TIERS, MAX_SKILLS, resolveSkill } from "@/lib/job-filters";
import { useSkillOptions } from "@/lib/queries";

/** Skills to filter by (any of them), shared by Discover Jobs and discovery automations. Typed aliases become the
 * skill's canonical name; names JobPilot doesn't know are refused. Skills a listing only mentions count when asked. */
export function SkillsFilter({ skills, tiers, onChange, id }: {
  skills: string[]; tiers: string[]; onChange: (skills: string[], tiers: string[]) => void; id?: string;
}) {
  const options = useSkillOptions().data;
  const mentionedId = useId();
  const mentioned = tiers.includes("mentioned");
  return (
    <div className="space-y-2">
      <TagInput id={id} value={skills} max={MAX_SKILLS} placeholder="Python, React…"
        accept={(t) => (options ? resolveSkill(options, t) : t)}
        suggestions={options?.map((o) => o.name)}
        onChange={(v) => onChange(v, v.length ? tiers : [])} />
      <label htmlFor={mentionedId} className="flex items-center gap-2 text-xs text-fg-muted">
        <Checkbox id={mentionedId} checked={mentioned} disabled={!skills.length}
          onCheckedChange={(c) => onChange(skills, c === true ? ALL_SKILL_TIERS : [])} />
        Also match skills a listing only mentions (not just required or preferred)
      </label>
    </div>
  );
}
