import { refusalFor } from '@/actions';
import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Select, type SelectOption } from '@/kit/Select';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import type { InboxRules } from '@/api/schema';
import {
  saveRules,
  type InboxRewriteChoice,
  type InboxRewriteConfig,
  type InboxRewriteModelChoice,
  type SaveRulesOptions,
} from './queries';

type SheetRules = Pick<InboxRules, 'rules'>;

interface RewriteSnapshot {
  rewrite: InboxRewriteConfig;
  models?: readonly InboxRewriteModelChoice[];
  pools?: readonly InboxRewriteChoice[];
  order: number;
}

/** What hiding does not reach: pull hiding changes this list alone. */
export const PUSH_NOTE = 'Pull hiding does not silence mobile or Slack push notifications — use Mute or a Push rule for that.';

/** Minimal explanation for the personal LLM rewrites setting. */
export const REWRITE_NOTE = 'Simplify unclear requests. Originals stay in Details.';

const DEFAULT_REWRITE: InboxRewriteConfig = { enabled: false, model: '', pool: '' };

function compatiblePoolsFor(
  model: InboxRewriteModelChoice | undefined,
  pools: readonly InboxRewriteChoice[],
): readonly InboxRewriteChoice[] {
  if (!model) return [];
  if (model.pools === undefined) return pools;
  const allowed = new Set(model.pools);
  return pools.filter((p) => allowed.has(p.id));
}

function pickDefaultModel(
  models: readonly InboxRewriteModelChoice[],
  pools: readonly InboxRewriteChoice[],
  preferredPool = '',
): string {
  const pick = (list: readonly InboxRewriteModelChoice[]) => {
    const haiku = list.find((m) => m.id === 'tico-low-1.0' || /haiku/i.test(m.id) || /haiku/i.test(m.name));
    return haiku?.id ?? list[0]?.id ?? '';
  };
  if (preferredPool !== '') {
    const forPool = models.filter((m) => compatiblePoolsFor(m, pools).some((p) => p.id === preferredPool));
    if (forPool.length > 0) return pick(forPool);
  }
  const routable = models.filter((m) => compatiblePoolsFor(m, pools).length > 0);
  if (routable.length > 0) return pick(routable);
  return pick(models);
}

function pickDefaultPool(pools: readonly InboxRewriteChoice[]): string {
  const def = pools.find((p) => p.id === 'default' || p.id === '' || p.name.toLowerCase() === 'default');
  return def?.id ?? pools[0]?.id ?? '';
}

function rewriteEqual(a: InboxRewriteConfig, b: InboxRewriteConfig): boolean {
  if (a.enabled !== b.enabled) return false;
  if (!a.enabled) return true;
  return a.model === b.model && a.pool === b.pool;
}

function rewriteIdentical(a: InboxRewriteConfig, b: InboxRewriteConfig): boolean {
  return a.enabled === b.enabled && a.model === b.model && a.pool === b.pool;
}

function toSelectOptions(choices: readonly InboxRewriteChoice[]): SelectOption[] {
  return choices.map((c) => ({ value: c.id, label: c.name }));
}

function rewriteValidationError(
  draft: InboxRewriteConfig,
  models: readonly InboxRewriteModelChoice[],
  pools: readonly InboxRewriteChoice[],
): string | null {
  if (!draft.enabled) return null;
  if (models.length === 0) {
    return pools.length === 0 ? 'No models or pools available for rewrites.' : 'No models available for rewrites.';
  }
  const selectedModel = models.find((m) => m.id === draft.model);
  if (!selectedModel) {
    return draft.model !== ''
      ? `Model ${draft.model} isn’t available. Choose another model.`
      : 'Choose a model to enable rewrites.';
  }
  const compat = compatiblePoolsFor(selectedModel, pools);
  if (compat.length === 0) {
    return pools.length === 0
      ? 'No pools available for rewrites.'
      : `No compatible pool is available for ${selectedModel.name}.`;
  }
  if (!compat.some((p) => p.id === draft.pool)) {
    if (draft.pool === '') return `Choose a pool for ${selectedModel.name}.`;
    const currentPool = pools.find((p) => p.id === draft.pool);
    return currentPool
      ? `${currentPool.name} isn’t available for ${selectedModel.name}. Choose a compatible pool.`
      : `Pool ${draft.pool} isn’t available. Choose a compatible pool.`;
  }
  return null;
}

/** The rules as the sheet's boxes hold them. The server keeps one text; the boxes are headings in it. */
export interface RuleSections {
  prioritize: string;
  deprioritize: string;
  hide: string;
  other: string;
}

/** One box per heading, in the order `composeRules` writes them. */
const BOXES = [
  { part: 'prioritize', label: 'Prioritize', placeholder: 'Customers and investors. Anything about contracts or payments.' },
  { part: 'deprioritize', label: 'Deprioritize', placeholder: 'Internal FYI threads. Calendar notices.' },
  { part: 'hide', label: 'Hide', placeholder: 'Newsletters, receipts and cold sales pitches.' },
] as const;

const HEADING = /^(prioritize|deprioritize|hide)\s*:\s*(.*)$/i;

/** A box's line that reads as a heading once its leading spaces go is written one space further in, so the next read
    keeps it in its box with the spaces it had. */
const asText = (line: string) => (HEADING.test(line.trimStart()) ? ` ${line}` : line);

/** Set before the Other box's first line when that line reads as a heading, so the next read keeps it in Other. A zero
    width space: the server trims the text it stores (`put_inbox_rules`), and neither its trim nor JavaScript's removes
    this character, while a reader of the rules does not see it. */
const KEEP_TEXT = '\u200b';

/** The rules' sections: a line starting `Prioritize:`, `Deprioritize:` or `Hide:` (any case, words allowed after the
    colon) begins that section; text before the first heading is `other`, so rules written with no heading are all
    `other`, word for word. A heading-like line set in by a space is text of the section it is in, read one space less,
    and a first line that starts with `KEEP_TEXT` is `other` text without it. */
export function parseRules(text: string): RuleSections {
  const found: Record<keyof RuleSections, string[]> = { prioritize: [], deprioritize: [], hide: [], other: [] };
  let current: keyof RuleSections = 'other';
  const kept = text.startsWith(KEEP_TEXT);
  for (const [i, raw] of (kept ? text.slice(KEEP_TEXT.length) : text).split(/\r?\n/).entries()) {
    let line = raw;
    const heading = kept && i === 0 ? null : HEADING.exec(line);
    if (heading?.[1] !== undefined) {
      current = heading[1].toLowerCase() as keyof RuleSections;
      line = heading[2] ?? '';
      if (!line.trim()) continue;
    } else if (line.startsWith(' ') && HEADING.test(line.trimStart())) line = line.slice(1);
    found[current].push(line);
  }
  const join = (lines: string[]) => lines.join('\n').trim();
  return { prioritize: join(found.prioritize), deprioritize: join(found.deprioritize), hide: join(found.hide), other: join(found.other) };
}

/** The one text the sections make: `other` as written, then each non-empty box under its heading, a blank line between
    them, any heading-like line set one space in, except the first line of `other`, which gets `KEEP_TEXT` in place
    of that space. `parseRules` reads it back. */
export function composeRules(sections: RuleSections): string {
  const text = (part: keyof RuleSections) => sections[part].trim().split('\n').map(asText).join('\n');
  // `other` is trimmed first, so a leading space is the escape `asText` added; `KEEP_TEXT` takes its place, keeping the
  // length the server limits (`RULES_MAX`) the same.
  const other = text('other');
  const blocks = [other.startsWith(' ') ? `${KEEP_TEXT}${other.slice(1)}` : other];
  for (const { part, label } of BOXES) {
    const body = text(part);
    if (body) blocks.push(`${label}:\n${body}`);
  }
  return blocks.filter(Boolean).join('\n\n');
}

export interface RulesSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  rules: string;
  /** The number of the read that brought these rules, in the order reads started (`read_seq`); 0 while loading. */
  readSeq: number;
  /** Current personal LLM rewrite settings from GET /api/v2/inbox/rules. */
  rewrite?: InboxRewriteConfig;
  /** Dynamic available models for LLM rewrites. */
  rewriteModels?: readonly InboxRewriteModelChoice[];
  /** Dynamic available pools for LLM rewrites. */
  rewritePools?: readonly InboxRewriteChoice[];
  /** Read sequence for `rewrite` / choices; defaults to `readSeq` when `rewrite` is given directly. */
  rewriteReadSeq?: number;
  /** True while the initial GET /api/v2/inbox/rules read is in flight. */
  rewriteLoading?: boolean;
  /** True when loading rewrite settings failed with no cached values. */
  rewriteError?: boolean;
  /** Retry loading rewrite settings after an error. */
  onRetryRewrite?: () => void;
  /** Called after rules are saved, so the page re-sorts by them. */
  onSaved?: () => void;
  /** Re-sort the Inbox by the rules as they are (shown when given). */
  onResort?: () => void;
}

/** The person's Inbox Rules: a plain-text box each for what to rank higher, lower and hide, older rules written under
    no heading kept until they move or clear them, and the personal LLM rewrites setting below them. Saving sends
    changed rules text and/or rewrite settings in one request. */
export function RulesSheet({
  open,
  onOpenChange,
  rules: read,
  readSeq,
  rewrite: readRewrite,
  rewriteModels,
  rewritePools,
  rewriteReadSeq,
  rewriteLoading = false,
  rewriteError = false,
  onRetryRewrite,
  onSaved,
  onResort,
}: RulesSheetProps) {
  const [newest, setNewest] = useState<{ answer: SheetRules; order: number } | null>(null);
  const fromRead = readSeq > (newest?.order ?? 0) ? { answer: { rules: read }, order: readSeq } : null;
  if (fromRead) setNewest(fromRead);
  const known = fromRead ?? newest;
  const rules = known ? known.answer.rules : read;

  const effectiveRewriteSeq = rewriteReadSeq ?? (readRewrite !== undefined ? readSeq : 0);
  const [newestRewrite, setNewestRewrite] = useState<RewriteSnapshot | null>(null);
  const fromRewriteRead =
    readRewrite !== undefined && effectiveRewriteSeq > (newestRewrite?.order ?? 0)
      ? {
          rewrite: readRewrite,
          models: rewriteModels ?? newestRewrite?.models,
          pools: rewritePools ?? newestRewrite?.pools,
          order: effectiveRewriteSeq,
        }
      : null;
  if (fromRewriteRead) setNewestRewrite(fromRewriteRead);
  const knownRewrite = fromRewriteRead ?? newestRewrite;
  const activeModels = knownRewrite?.models ?? rewriteModels;
  const activePools = knownRewrite?.pools ?? rewritePools;
  const availableModels = activeModels ?? [];
  const availablePools = activePools ?? [];
  const storedRewrite = knownRewrite?.rewrite ?? readRewrite ?? DEFAULT_REWRITE;

  const [filled, setFilled] = useState(rules);
  const [draft, setDraft] = useState(() => parseRules(rules));
  const [filledRewrite, setFilledRewrite] = useState<InboxRewriteConfig>(storedRewrite);
  const [rewriteDraft, setRewriteDraft] = useState<InboxRewriteConfig>(storedRewrite);
  const [wasOpen, setWasOpen] = useState(open);
  const reopened = open && !wasOpen;
  if (wasOpen !== open) setWasOpen(open);
  const untouched = composeRules(draft) === composeRules(parseRules(filled));
  if (reopened || (untouched && filled !== rules)) {
    setFilled(rules);
    setDraft(parseRules(rules));
  }
  const rewriteUntouched = rewriteEqual(rewriteDraft, filledRewrite);
  if (reopened || (rewriteUntouched && !rewriteIdentical(filledRewrite, storedRewrite))) {
    setFilledRewrite(storedRewrite);
    setRewriteDraft(storedRewrite);
  }

  const [busy, setBusy] = useState(false);

  const stored = parseRules(rules);
  const composed = composeRules(draft);
  const textChanged = composed !== composeRules(stored);
  const rewriteChanged = !rewriteEqual(rewriteDraft, filledRewrite);
  const hasChanges = textChanged || rewriteChanged;
  const rewriteIssue = rewriteValidationError(rewriteDraft, availableModels, availablePools);
  const rewriteBlocked = rewriteChanged && rewriteDraft.enabled && rewriteIssue !== null;

  const save = async () => {
    if (rewriteBlocked) return;
    setBusy(true);
    try {
      const sentRewrite: InboxRewriteConfig | undefined = rewriteChanged
        ? rewriteDraft.enabled
          ? rewriteDraft
          : { enabled: false, model: filledRewrite.model, pool: filledRewrite.pool }
        : undefined;
      const resort = !!onSaved && textChanged;
      const opts: SaveRulesOptions = {};
      if (resort) opts.reread = false;
      if (sentRewrite) {
        opts.rewrite = sentRewrite;
        opts.expected_rewrite = filledRewrite;
      }
      const saved = textChanged
        ? Object.keys(opts).length > 0
          ? await saveRules(composed, opts)
          : await saveRules(composed)
        : await saveRules(undefined, opts);
      const order = saved.after_read + 0.5;
      if (saved.rules !== undefined) {
        setNewest((had) => (had && had.order > order ? had : { answer: saved, order }));
        setFilled(saved.rules);
        setDraft(parseRules(saved.rules));
      }
      const savedRewrite = saved.rewrite ?? sentRewrite;
      if (savedRewrite) {
        const nextModels = saved.rewrite_models ?? activeModels;
        const nextPools = saved.rewrite_pools ?? activePools;
        setNewestRewrite((had) =>
          had && had.order > order
            ? had
            : { rewrite: savedRewrite, models: nextModels, pools: nextPools, order },
        );
        setFilledRewrite(savedRewrite);
        setRewriteDraft(savedRewrite);
      }
      onOpenChange(false);
      if (onSaved && textChanged) onSaved();
      else toast({ text: 'Filters saved' });
    } catch (e) {
      toast(refusalFor(e, "Couldn't save your rules"));
    } finally {
      setBusy(false);
    }
  };

  const edit = (part: keyof RuleSections) => (value: string) => {
    setDraft((d) => ({ ...d, [part]: value }));
  };

  const toggleRewrite = (enabled: boolean) => {
    setRewriteDraft((prev) => {
      if (!enabled) return { ...prev, enabled: false };
      const model = prev.model !== '' ? prev.model : pickDefaultModel(availableModels, availablePools, prev.pool);
      const modelObj = availableModels.find((m) => m.id === model);
      const compat = modelObj ? compatiblePoolsFor(modelObj, availablePools) : availablePools;
      const pool = prev.pool !== '' ? prev.pool : pickDefaultPool(compat);
      return { enabled: true, model, pool };
    });
  };

  const rewriteUnavailable = !knownRewrite && readRewrite === undefined && (rewriteLoading || rewriteError);
  const selectedModel = availableModels.find((m) => m.id === rewriteDraft.model);
  const visiblePools = selectedModel ? compatiblePoolsFor(selectedModel, availablePools) : availablePools;
  const modelOptions = toSelectOptions(availableModels);
  const poolOptions = toSelectOptions(visiblePools);

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Inbox rules"
      description="Say what to prioritize, deprioritize, or hide. High-confidence hidden emails may be archived in Gmail and hidden threads marked done; tasks stay open."
      actions={
        <>
          {onResort && (
            <Button
              disabled={busy || hasChanges}
              onClick={() => {
                onOpenChange(false);
                onResort();
              }}
            >
              Re-sort
            </Button>
          )}
          <Button variant="primary" busy={busy} disabled={!hasChanges || rewriteBlocked} onClick={() => void save()}>
            Save
          </Button>
        </>
      }
    >
      <div className="ibx-rules">
        {BOXES.map(({ part, label, placeholder }) => (
          <Field key={part} label={label} area value={draft[part]} onValueChange={edit(part)} placeholder={placeholder} />
        ))}
        {(stored.other || draft.other) && (
          <Field label="Other (from your earlier rules)" area value={draft.other} onValueChange={edit('other')} />
        )}
        <div className="ibx-rewrite">
          <div className="ibx-rewrite-toggle">
            <Switch
              label="LLM rewrites"
              checked={rewriteDraft.enabled}
              disabled={busy || rewriteUnavailable}
              onCheckedChange={toggleRewrite}
            />
            <p className="ibx-rewrite-note">{REWRITE_NOTE}</p>
            {rewriteError && !knownRewrite && readRewrite === undefined && (
              <p className="ibx-rewrite-err" role="alert">
                Couldn’t load rewrite settings.
                {onRetryRewrite && (
                  <>
                    {' '}
                    <Button variant="quiet" onClick={onRetryRewrite}>
                      Retry
                    </Button>
                  </>
                )}
              </p>
            )}
          </div>
          {rewriteDraft.enabled && (
            <>
              <div className="ibx-rewrite-fields">
                <Select
                  label="Model"
                  options={modelOptions}
                  value={modelOptions.some((o) => o.value === rewriteDraft.model) ? rewriteDraft.model : null}
                  placeholder={modelOptions.length === 0 ? 'No models available' : 'Choose a model'}
                  disabled={busy || modelOptions.length === 0}
                  onValueChange={(model) => setRewriteDraft((prev) => ({ ...prev, model }))}
                />
                <Select
                  label="Pool"
                  options={poolOptions}
                  value={poolOptions.some((o) => o.value === rewriteDraft.pool) ? rewriteDraft.pool : null}
                  placeholder={
                    poolOptions.length === 0
                      ? availablePools.length === 0
                        ? 'No pools available'
                        : 'No compatible pools'
                      : 'Choose a pool'
                  }
                  disabled={busy || poolOptions.length === 0}
                  onValueChange={(pool) => setRewriteDraft((prev) => ({ ...prev, pool }))}
                />
              </div>
              {rewriteIssue && (
                <p className="ibx-rewrite-err" role="alert">
                  {rewriteIssue}
                </p>
              )}
            </>
          )}
        </div>
      </div>
      <p className="ibx-note">{PUSH_NOTE}</p>
    </Dialog>
  );
}
