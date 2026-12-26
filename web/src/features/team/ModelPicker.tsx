import { Radio } from '@base-ui/react/radio';
import { RadioGroup } from '@base-ui/react/radio-group';
import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type { BotFallbackSetting } from '@/api/schema';
import { useAction } from '@/actions';
import { useDirectory } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { FoldButton } from '@/kit/SectionHead';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { effortLabel, modelName, needsNewerCodex, pickable, routeTo, startEffort } from './model';
import { agentQuery, COMPACT_AT, computersQuery, modelsQuery, type AgentRow, type FallbackPick } from './queries';
import './team.css';

const COMPACT = [
  { value: '', label: 'Default' },
  ...COMPACT_AT.map((n) => ({ value: String(n), label: n >= 1000000 ? `${n / 1000000}M` : `${n / 1000}K` })),
];

/**
 * The model picker (mates.js modelPanel): Harness, Model, Effort, then More (where it compacts), then Apply. Every
 * choice and every default comes from GET /api/v2/models; nothing here names a model.
 */
export function ModelPicker({
  agent,
  also = [],
  fallback,
  open,
  onOpenChange,
}: {
  agent: AgentRow;
  /** The computer's "All agents" row: the same pick for these too. */
  also?: readonly AgentRow[];
  fallback?: { saved: BotFallbackSetting | null; onSave: (pick: FallbackPick) => void };
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { data } = useQuery({ ...modelsQuery, enabled: open });
  const detail = useQuery({ ...agentQuery(agent.slug), enabled: open && !fallback && !also.length }).data;
  // The computer the agents are on ("All agents" are all on one): a model its Codex is too old for is marked.
  const computer = useQuery({ ...computersQuery, enabled: open }).data?.find((c) => c.id === agent.machine?.runner_id);
  const codex = computer?.readiness?.runtimes?.codex;
  const apply = useAction('agents.setModel');
  const compactAt = useAction('agents.setCompact');
  // A batch starts with no harness chosen, so each agent stays on its own unless one is picked.
  const [harness, setHarness] = useState(fallback ? fallback.saved?.harness ?? '' : also.length ? '' : agent.harness ?? '');
  const [model, setModel] = useState(fallback ? fallback.saved?.model ?? '' : agent.model || agent.resolved_model || '');
  const [effort, setEffort] = useState(fallback ? fallback.saved?.reasoning_effort ?? '' : agent.reasoning_effort ?? '');
  const [more, setMore] = useState(false);
  const [saving, setSaving] = useState(false);
  const [compact, setCompact] = useState<string | null>(null);
  const savedCompact = detail?.compact_at ? String(detail.compact_at) : '';
  const compactNow = compact ?? savedCompact;

  // A harness no longer offered stays listed only when every agent being changed is on it (older rows: their runtime).
  const own = (a: AgentRow) => a.harness || a.resolved_runtime || '';
  const all = [agent, ...also];
  const modelOf = (a: AgentRow) => a.model || a.resolved_model || '';
  // A batch moves the computer's agents Tico runs, so it never offers an external harness.
  const keep = {
    ...(all.every((a) => own(a) === own(agent)) ? { harness: own(agent) } : {}),
    ...(all.every((a) => modelOf(a) === modelOf(agent)) ? { model: modelOf(agent) } : {}),
  };
  const catalog = fallback && data ? {
    ...data,
    models: data.models.map((m) => ({
      ...m,
      harnesses: m.harnesses?.length ? m.harnesses : m.runtime ? [m.runtime] : [],
    })),
  } : data;
  const { models: usable, harnesses } = pickable(catalog, fallback ? { managed: true } : { ...keep, managed: also.length > 0 });
  const selectedHarness = fallback && !harnesses.some((h) => h.id === harness) ? '' : harness;
  const models = usable.filter((m) => !selectedHarness || !m.harnesses || m.harnesses.includes(selectedHarness));
  const chosen = models.find((m) => m.id === model);
  const efforts = chosen?.efforts ?? [];

  // A new model starts at its own default, never an effort carried over from another model.
  const saved = fallback
    ? { model: fallback.saved?.model, effort: fallback.saved?.reasoning_effort }
    : also.length ? {} : { model: modelOf(agent), effort: agent.reasoning_effort };
  const pickHarness = (h: string) => {
    setHarness(h);
    const fits = usable.filter((m) => !m.harnesses || m.harnesses.includes(h));
    if (!fits.some((m) => m.id === model)) {
      setModel(fits[0]?.id ?? '');
      setEffort(startEffort(fits[0], saved));
    }
  };
  const pickModel = (id: string) => {
    setModel(id);
    setEffort(startEffort(usable.find((m) => m.id === id), saved));
  };
  const differs = (a: AgentRow) => model !== (a.model || a.resolved_model || '') || effort !== (a.reasoning_effort ?? '') || (!!harness && harness !== (a.harness ?? ''));
  const moving = [agent, ...also].filter(differs);
  const modelChanged = moving.length > 0;
  // A turn under way keeps the model it started on: the person is told before Apply that the change waits for the next.
  const busy = useDirectory((d) => moving.some((a) => !!d.byId[a.id]?.working)) ?? false;
  const compactChanged = compactNow !== savedCompact;
  const fallbackHarness = selectedHarness || (chosen && harnesses.find((h) => !chosen.harnesses || chosen.harnesses.includes(h.id))?.id);
  const sameFallbackModel = fallback?.saved?.model === model && fallback?.saved?.harness === fallbackHarness;
  const canSaveFallback = !!chosen && !!fallbackHarness && (!sameFallbackModel || (effort || chosen.default_effort || '') !== fallback?.saved?.reasoning_effort);
  const save = async () => {
    if (fallback) {
      onOpenChange(false);
      if (fallbackHarness) fallback.onSave({
        harness: fallbackHarness,
        model,
        ...(effort ? { effort } : {}),
        ...(sameFallbackModel && fallback.saved?.compact_at != null ? { compact_at: fallback.saved.compact_at } : {}),
      });
      return;
    }
    const batch = also.length > 0;
    if (batch) onOpenChange(false);
    else setSaving(true);
    try {
      // Both edits advance the same configuration revision. The model change must use the revision from compact-at.
      if (compactChanged) {
        const result = await compactAt.run({ slug: agent.slug, at: compactNow ? Number(compactNow) : null });
        if (!result.ok) return;
      }
      await Promise.all(moving.map((a) => {
        // No harness chosen: each stays on its own where the model runs there, else moves to the model's first offered one.
        const to = harness || routeTo(chosen?.harnesses, own(a), data?.harnesses);
        return apply.run({ slug: a.slug, model, ...(effort ? { effort } : {}), ...(to ? { harness: to } : {}) });
      }));
    } finally {
      if (!batch) {
        setSaving(false);
        onOpenChange(false);
      }
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => !saving && onOpenChange(next)}
      title={fallback ? "Fallback model" : "Model"}
      className={fallback ? "mp-fallback" : undefined}
      actions={
        <>
          <Button disabled={saving} onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button
            variant="primary"
            disabled={saving || (fallback ? !canSaveFallback : !model || (modelChanged ? !chosen : !compactChanged))}
            onClick={() => save()}
          >
            Apply
          </Button>
        </>
      }
    >
      {harnesses.length > 1 && (
        <div className="f">
          <span className="f-label">Harness</span>
          <Segmented className="is-fill" label="Harness" options={harnesses.map((h) => ({ value: h.id, label: h.name }))} value={selectedHarness} onValueChange={pickHarness} />
        </div>
      )}
      <div className="f">
        <span className="f-label">Model</span>
        <RadioGroup className="mp-list" value={model} onValueChange={(id) => pickModel(id as string)} aria-label="Model">
          {models.map((m) => {
            const update = needsNewerCodex(m, codex);
            return (
              <label key={m.id} className={m.id === model ? 'radio is-on' : 'radio'}>
                <Radio.Root value={m.id} className="radio-box" />
                <span className="mp-name">{modelName(m.label)}</span>
                {update && <em title={`${computer?.label ?? 'Its computer'} has Codex ${update.installed}: update Codex there to run this model`}>Needs Codex {update.min}</em>}
                {!fallback && m.id === data?.default?.model && <em>Default</em>}
              </label>
            );
          })}
        </RadioGroup>
      </div>
      {efforts.length > 0 && (
        <div className="f">
          <span className="f-label">Effort</span>
          <Segmented className="is-fill" label="Effort" options={['', ...efforts].map((e) => ({ value: e, label: effortLabel(e) }))} value={effort} onValueChange={setEffort} />
        </div>
      )}
      {!fallback && busy && (
        <p className="mp-note" role="note">
          {also.length ? 'Agents working now finish their turn on their current model;' : `${agent.display_name || 'This agent'} is working now: this turn finishes on its current model;`} the new default model applies from the next turn (task overrides keep their own).
        </p>
      )}
      {!fallback && !also.length && <FoldButton name="More" open={more} onToggle={() => setMore(!more)} />}
      {!fallback && more && !also.length && <Select label="Compact" options={COMPACT} value={compactNow} onValueChange={setCompact} />}
    </Dialog>
  );
}
