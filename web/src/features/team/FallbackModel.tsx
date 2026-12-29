import { useState } from 'react';
import { refusalFor } from '@/actions';
import { ApiError } from '@/api/client';
import type { BotDetail, BotFallbackSetting, ModelChoices } from '@/api/schema';
import { useActorIdentity } from '@/data';
import { Link } from '@/kit/Link';
import { toast } from '@/kit/Toast';
import { effortLabel, modelName, whoHref } from './model';
import { ModelPicker } from './ModelPicker';
import { PickLine } from './parts';
import { setAgentFallback, type AgentRow, type FallbackPick } from './queries';

const OPTIONS = [
  { value: 'automatic', label: 'Automatic' },
  { value: 'model', label: 'Choose a model' },
];

export function FallbackModel({ agent, detail, models }: { agent?: AgentRow; detail?: BotDetail; models?: ModelChoices }) {
  const [editing, setEditing] = useState<{ saved: BotFallbackSetting | null; revision: number } | null>(null);
  const [saving, setSaving] = useState(false);
  const source = detail?.shared_from;
  const original = useActorIdentity(source ? `bot:${source}` : undefined);
  if (!detail || detail.fallback === undefined) return null;
  const fallback = detail.fallback;
  const revision = detail.revision;
  const model = fallback && modelName(models?.models.find((m) => m.id === fallback.model)?.label ?? fallback.model);
  const harness = fallback && (models?.harnesses.find((h) => h.id === fallback.harness)?.name ?? fallback.harness);
  const shown = fallback ? `${model} · ${harness} · ${effortLabel(fallback.reasoning_effort)}` : 'Automatic';
  const send = async (choice: FallbackPick | null, expected: number) => {
    setSaving(true);
    try {
      await setAgentFallback(detail.slug, choice, expected);
    } catch (error) {
      toast(error instanceof ApiError && error.code === 'version_conflict'
        ? { text: 'Someone changed this agent. The setting is refreshing.', kind: 'failed' }
        : refusalFor(error, "Couldn't save the fallback model"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fallback-model" data-target="setting:fallback-model">
      <PickLine
        label="Fallback model"
        value={fallback ? '' : 'automatic'}
        shown={shown}
        options={OPTIONS}
        disabled={saving}
        onPick={agent?.can_manage && revision && !source ? (value) => {
          if (value === 'automatic') void send(null, revision);
          else setEditing({ saved: fallback, revision });
        } : undefined}
      />
      {(!fallback || source) && <div className="fallback-model-note">
        {!fallback && <span>Tico picks another provider that is signed in.</span>}
        {source && (
          <span>
            Follows the original.{' '}
            <Link href={`${original ? whoHref(original) : `/team/${encodeURIComponent(source)}`}?tab=settings`}>
              {original ? `Open ${original.name}` : 'Open the original'}
            </Link>
          </span>
        )}
      </div>}
      {agent?.can_manage && !source && editing && (
        <ModelPicker
          agent={agent}
          fallback={{ saved: editing.saved, onSave: (choice) => void send(choice, editing.revision) }}
          open
          onOpenChange={(open) => !open && setEditing(null)}
        />
      )}
    </div>
  );
}
