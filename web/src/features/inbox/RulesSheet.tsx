import { Popover as BasePopover } from '@base-ui/react/popover';
import { Radio } from '@base-ui/react/radio';
import { RadioGroup } from '@base-ui/react/radio-group';
import { refusalFor } from '@/actions';
import { useId, useState } from 'react';
import { Button, FillContext } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { sheetRef, sheetScrim, usePlacement } from '@/kit/Popover';
import { Segmented } from '@/kit/Segmented';
import { Select, type SelectOption } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import type { InboxRules } from '@/api/schema';
import {
  saveRules,
  type InboxRewriteChoice,
  type InboxRewriteConfig,
  type InboxRewriteModelChoice,
  type SaveRulesOptions,
} from './queries';
import './rewriteModelPicker.css';

type SheetRules = Pick<InboxRules, 'rules'>;

interface RewriteSnapshot {
  rewrite: InboxRewriteConfig;
  unset: boolean;
  models?: readonly InboxRewriteModelChoice[];
  pools?: readonly InboxRewriteChoice[];
  order: number;
}

interface RewriteState {
  newest: RewriteSnapshot | null;
  filled: InboxRewriteConfig;
  /** `filled` is the server's placeholder: no summary setting was ever saved. */
  unset: boolean;
  /** The very object `filled` until the person touches the setting. */
  draft: InboxRewriteConfig;
}

/** What hiding does not reach: pull hiding changes this list alone. */
export const PUSH_NOTE = 'Pull hiding does not silence mobile or Slack push notifications — use Mute or a Push rule for that.';

type SummaryMode = 'all' | 'unclear' | 'off';

const SUMMARY_MODES: readonly SelectOption<SummaryMode>[] = [
  { value: 'all', label: 'Summarize all' },
  { value: 'unclear', label: 'Summarize unclear items' },
  { value: 'off', label: 'Off' },
];

/** Mail and structured cards (sends, holds, keys) are never summarized. */
const SUMMARY_NOTES: Partial<Record<SummaryMode, string>> = {
  all: 'Shorten messages, requests and updates. Originals stay available. Emails and sensitive actions stay as written.',
  unclear: 'Shorten unclear requests. Originals stay available. Emails and sensitive actions stay as written.',
};

/** Historical pool id for the viewer's personal subscription pool (Claude, Codex, Antigravity). */
export const CLAUDE_PLAN_POOL_ID = 'claude-plan';

/** Fallback display label when the personal subscription pool has no server-supplied name or is unavailable. */
export const PERSONAL_POOL_FALLBACK = 'Personal pool';

/** Note shown when the personal subscription pool is selected for summaries. */
export const PERSONAL_PLAN_NOTE =
  'Uses your personal plan on your Tico computer (may be shared). Pauses if unavailable — no fallback.';

const DEFAULT_REWRITE: InboxRewriteConfig = { enabled: false, model: '', pool: '' };
const PREFERRED_CLAUDE_PLAN_MODEL = 'claude-sonnet-5-6';
const PLAN_RUNTIME_ORDER = ['claude', 'codex', 'antigravity'] as const;
const PLAN_RUNTIME_LABELS: Record<string, string> = {
  claude: 'Claude',
  codex: 'Codex',
  antigravity: 'Antigravity',
};

function planRuntimeOf(model: InboxRewriteModelChoice): string {
  const runtime = model.runtime?.trim().toLowerCase();
  return runtime || 'claude';
}

function runtimeRank(runtime: string): number {
  const idx = (PLAN_RUNTIME_ORDER as readonly string[]).indexOf(runtime);
  return idx === -1 ? PLAN_RUNTIME_ORDER.length : idx;
}

function runtimeLabel(runtime: string): string {
  return PLAN_RUNTIME_LABELS[runtime] ?? (runtime.slice(0, 1).toUpperCase() + runtime.slice(1));
}

function planRuntimesFor(models: readonly InboxRewriteModelChoice[]): string[] {
  const present = new Set(models.map(planRuntimeOf));
  const ordered: string[] = [];
  for (const rt of PLAN_RUNTIME_ORDER) {
    if (present.has(rt)) ordered.push(rt);
  }
  for (const rt of present) {
    if (!ordered.includes(rt)) ordered.push(rt);
  }
  return ordered;
}

function compatibleModelsFor(
  poolId: string,
  models: readonly InboxRewriteModelChoice[],
): readonly InboxRewriteModelChoice[] {
  if (poolId === '') return [];
  const filtered = models.filter((m) => m.pools === undefined || m.pools.includes(poolId));
  if (poolId !== CLAUDE_PLAN_POOL_ID) return filtered;
  return [...filtered].sort((a, b) => runtimeRank(planRuntimeOf(a)) - runtimeRank(planRuntimeOf(b)));
}

function preferredClaudePlanModel(compat: readonly InboxRewriteModelChoice[]): string | undefined {
  return compat.find((m) => m.id === PREFERRED_CLAUDE_PLAN_MODEL && planRuntimeOf(m) === 'claude')?.id;
}

function defaultModelFor(poolId: string, compat: readonly InboxRewriteModelChoice[]): string {
  if (poolId === CLAUDE_PLAN_POOL_ID) {
    const preferred = preferredClaudePlanModel(compat);
    if (preferred) return preferred;
  }
  return compat[0]?.id ?? '';
}

function pickDefaultPool(
  pools: readonly InboxRewriteChoice[],
  models: readonly InboxRewriteModelChoice[],
  preferredModel = '',
): string {
  if (preferredModel !== '') {
    const forModel = pools.filter((p) => compatibleModelsFor(p.id, models).some((m) => m.id === preferredModel));
    if (forModel.length > 0) return forModel[0]?.id ?? '';
  }
  const routable = pools.filter((p) => compatibleModelsFor(p.id, models).length > 0);
  if (routable.length > 0) return routable[0]?.id ?? '';
  return pools[0]?.id ?? '';
}

function poolDisplayName(choice: InboxRewriteChoice): string {
  const name = choice.name.trim();
  if (name) return name;
  return choice.id === CLAUDE_PLAN_POOL_ID ? PERSONAL_POOL_FALLBACK : `Pool ${choice.id}`;
}

function poolLabel(poolId: string): string {
  return poolId === CLAUDE_PLAN_POOL_ID ? PERSONAL_POOL_FALLBACK : `Pool ${poolId}`;
}

const summarizesAll = (cfg: InboxRewriteConfig) => cfg.summarize_all === true;

function modeOf(cfg: InboxRewriteConfig): SummaryMode {
  if (!cfg.enabled) return 'off';
  return summarizesAll(cfg) ? 'all' : 'unclear';
}

function rewriteEqual(a: InboxRewriteConfig, b: InboxRewriteConfig): boolean {
  if (a.enabled !== b.enabled) return false;
  if (!a.enabled) return true;
  return summarizesAll(a) === summarizesAll(b) && a.model === b.model && a.pool === b.pool;
}

function rewriteIdentical(a: InboxRewriteConfig, b: InboxRewriteConfig): boolean {
  return (
    a.enabled === b.enabled && summarizesAll(a) === summarizesAll(b) && a.model === b.model && a.pool === b.pool
  );
}

/** The draft to change the mode of. The pool and model of a setting never saved are nobody's choice until the person
    touches it, so they are left out and `withMode` picks: the placeholder is the paid Gateway even with a plan connected. */
function chosenIn({ filled, unset, draft }: RewriteState): InboxRewriteConfig {
  return unset && draft === filled ? { ...draft, model: '', pool: '' } : draft;
}

/** `prev` in another mode. A saved pool and model are kept even while unavailable; in a setting never saved (`unset`)
    ones that do not work are replaced by a pair that does. Off says `summarize_all: false` outright, as does unclear-only
    where `saved` had the field. */
function withMode(
  prev: InboxRewriteConfig,
  mode: SummaryMode,
  { filled: saved, unset }: Pick<RewriteState, 'filled' | 'unset'>,
  models: readonly InboxRewriteModelChoice[],
  pools: readonly InboxRewriteChoice[],
): InboxRewriteConfig {
  const flag = mode === 'unclear' && saved.summarize_all === undefined ? {} : { summarize_all: mode === 'all' };
  if (mode === 'off') return { enabled: false, model: prev.model, pool: prev.pool, ...flag };
  const replace = unset && !prev.enabled && rewriteValidationError({ ...prev, enabled: true }, models, pools) !== null;
  const had = replace ? { model: '', pool: '' } : prev;
  const pool = had.pool || pickDefaultPool(pools, models, had.model);
  const known = pools.some((p) => p.id === pool);
  const model = had.model || (known ? defaultModelFor(pool, compatibleModelsFor(pool, models)) : '');
  return { enabled: true, model, pool, ...flag };
}

function toSelectOptions(choices: readonly InboxRewriteChoice[]): SelectOption[] {
  return choices.map((c) => ({ value: c.id, label: c.name }));
}

function toPoolSelectOptions(choices: readonly InboxRewriteChoice[]): SelectOption[] {
  return choices.map((c) => ({ value: c.id, label: poolDisplayName(c) }));
}

function rewriteValidationError(
  draft: InboxRewriteConfig,
  models: readonly InboxRewriteModelChoice[],
  pools: readonly InboxRewriteChoice[],
): string | null {
  if (!draft.enabled) return null;
  if (pools.length === 0) {
    return models.length === 0 ? 'No pools or models available for summaries.' : 'No pools available for summaries.';
  }
  const selectedPool = pools.find((p) => p.id === draft.pool);
  if (!selectedPool) {
    return draft.pool !== ''
      ? `${poolLabel(draft.pool)} isn’t available. Choose another pool.`
      : 'Choose a pool to turn on summaries.';
  }
  if (models.length === 0) {
    return 'No models available for summaries.';
  }
  const poolName = poolDisplayName(selectedPool);
  const compat = compatibleModelsFor(selectedPool.id, models);
  if (compat.length === 0) {
    return `No compatible models are available for ${poolName}.`;
  }
  if (!compat.some((m) => m.id === draft.model)) {
    if (draft.model === '') return `Choose a model for ${poolName}.`;
    const currentModel = models.find((m) => m.id === draft.model);
    return currentModel
      ? `${currentModel.name} isn’t available for ${poolName}. Choose a compatible model.`
      : `Model ${draft.model} isn’t available. Choose a compatible model.`;
  }
  return null;
}

interface PlanModelFieldProps {
  models: readonly InboxRewriteModelChoice[];
  value: string;
  placeholder: string;
  disabled: boolean;
  sheetOpen: boolean;
  onValueChange: (model: string) => void;
}

function PlanModelField({ models, value, placeholder, disabled, sheetOpen, onValueChange }: PlanModelFieldProps) {
  const labelId = useId();
  const at = usePlacement();
  const [pickerOpen, setPickerOpen] = useState(false);
  const [viewedRuntime, setViewedRuntime] = useState<string | null>(null);
  if (pickerOpen && (!sheetOpen || disabled)) {
    setPickerOpen(false);
    setViewedRuntime(null);
  }
  const isOpen = pickerOpen && sheetOpen && !disabled;

  const runtimes = planRuntimesFor(models);
  const selectedModel = models.find((m) => m.id === value);
  const selectedRuntime = selectedModel ? planRuntimeOf(selectedModel) : undefined;
  const activeRuntime =
    viewedRuntime && runtimes.includes(viewedRuntime)
      ? viewedRuntime
      : selectedRuntime && runtimes.includes(selectedRuntime)
        ? selectedRuntime
        : (runtimes[0] ?? 'claude');
  const runtimeModels = models.filter((m) => planRuntimeOf(m) === activeRuntime);

  const handleOpenChange = (next: boolean) => {
    if (next) setViewedRuntime(null);
    setPickerOpen(next);
  };

  return (
    <BasePopover.Root open={isOpen} onOpenChange={handleOpenChange} modal={at.sheet}>
      <div className="f">
        <span id={labelId} className="f-label">
          Model
        </span>
        <BasePopover.Trigger
          disabled={disabled}
          aria-labelledby={labelId}
          className={['field is-wide is-select', disabled && 'is-disabled'].filter(Boolean).join(' ')}
        >
          {selectedModel ? <span className="ibx-mp-val">{selectedModel.name}</span> : <span className="ph">{placeholder}</span>}
          <Icon name="chevdown" />
        </BasePopover.Trigger>
      </div>
      <BasePopover.Portal>
        {at.sheet && <BasePopover.Backdrop className={sheetScrim} />}
        <BasePopover.Positioner className={at.layer} style={at.style} side="bottom" align="start" sideOffset={6}>
          <BasePopover.Popup ref={sheetRef} className={`ibx-mp-pop ${at.look}`} aria-label="Choose model">
            <FillContext value>
              {runtimes.length > 1 && (
                <div className="f">
                  <span className="f-label">Harness</span>
                  <Segmented
                    className="ibx-mp-seg"
                    label="Harness"
                    options={runtimes.map((rt) => ({ value: rt, label: runtimeLabel(rt) }))}
                    value={activeRuntime}
                    onValueChange={setViewedRuntime}
                  />
                </div>
              )}
              <div className="f">
                <span className="f-label">Model</span>
                <RadioGroup
                  className="ibx-mp-list"
                  value={value}
                  onValueChange={(next, details) => {
                    const id = String(next);
                    if (!id) return;
                    onValueChange(id);
                    const key = details.event instanceof KeyboardEvent ? details.event.key : '';
                    if (!key.startsWith('Arrow')) setPickerOpen(false);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      setPickerOpen(false);
                    }
                  }}
                  aria-label="Model"
                >
                  {runtimeModels.map((m) => {
                    const isOn = m.id === value;
                    return (
                      <label
                        key={m.id}
                        className={isOn ? 'radio is-on' : 'radio'}
                        onClick={() => {
                          if (isOn) setPickerOpen(false);
                        }}
                      >
                        <Radio.Root value={m.id} className="radio-box" />
                        <span className="ibx-mp-name">{m.name}</span>
                      </label>
                    );
                  })}
                </RadioGroup>
              </div>
            </FillContext>
          </BasePopover.Popup>
        </BasePopover.Positioner>
      </BasePopover.Portal>
    </BasePopover.Root>
  );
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
  /** Current personal summary settings from GET /api/v2/inbox/rules. */
  rewrite?: InboxRewriteConfig;
  /** No summary setting was ever saved, so `rewrite` is a placeholder. */
  rewriteUnset?: boolean;
  /** Dynamic available models for summaries. */
  rewriteModels?: readonly InboxRewriteModelChoice[];
  /** Dynamic available pools for summaries. */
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
    no heading kept until they move or clear them, and the personal summaries setting below them. Saving sends
    changed rules text and/or rewrite settings in one request. */
export function RulesSheet({
  open,
  onOpenChange,
  rules: read,
  readSeq,
  rewrite: readRewrite,
  rewriteUnset = false,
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
  const [rewriteState, setRewriteState] = useState<RewriteState>(() => {
    const initial = readRewrite ?? DEFAULT_REWRITE;
    return {
      newest:
        readRewrite !== undefined && effectiveRewriteSeq > 0
          ? { rewrite: readRewrite, unset: rewriteUnset, models: rewriteModels, pools: rewritePools, order: effectiveRewriteSeq }
          : null,
      filled: initial,
      unset: rewriteUnset,
      draft: initial,
    };
  });
  const fromRewriteRead =
    readRewrite !== undefined && effectiveRewriteSeq > (rewriteState.newest?.order ?? 0)
      ? {
          rewrite: readRewrite,
          unset: rewriteUnset,
          models: rewriteModels ?? rewriteState.newest?.models,
          pools: rewritePools ?? rewriteState.newest?.pools,
          order: effectiveRewriteSeq,
        }
      : null;
  const knownRewrite = fromRewriteRead ?? rewriteState.newest;
  const activeModels = knownRewrite?.models ?? rewriteModels;
  const activePools = knownRewrite?.pools ?? rewritePools;
  const availableModels = activeModels ?? [];
  const availablePools = activePools ?? [];
  const storedRewrite = knownRewrite?.rewrite ?? readRewrite ?? DEFAULT_REWRITE;
  const storedUnset = knownRewrite?.unset ?? rewriteUnset;

  const [filled, setFilled] = useState(rules);
  const [draft, setDraft] = useState(() => parseRules(rules));
  const [wasOpen, setWasOpen] = useState(open);
  const reopened = open && !wasOpen;
  if (wasOpen !== open) setWasOpen(open);
  const untouched = composeRules(draft) === composeRules(parseRules(filled));
  if (reopened || (untouched && filled !== rules)) {
    setFilled(rules);
    setDraft(parseRules(rules));
  }
  const rewriteTouched = (state: RewriteState) =>
    state.unset ? state.draft !== state.filled : !rewriteEqual(state.draft, state.filled);
  const syncRewrite =
    reopened ||
    (!rewriteTouched(rewriteState) &&
      (rewriteState.unset !== storedUnset || !rewriteIdentical(rewriteState.filled, storedRewrite)));
  const rewriteNow: RewriteState = syncRewrite
    ? { newest: knownRewrite, filled: storedRewrite, unset: storedUnset, draft: storedRewrite }
    : { ...rewriteState, newest: knownRewrite };
  if (fromRewriteRead || syncRewrite) setRewriteState(rewriteNow);
  const { filled: filledRewrite, draft: rewriteDraft } = rewriteNow;
  /** A setting never saved is drawn as Summarize all on a pool and model that work, when there are any. */
  const suggestionFor = (state: RewriteState): InboxRewriteConfig | null => {
    if (!state.unset || rewriteTouched(state)) return null;
    const next = withMode(chosenIn(state), 'all', state, availableModels, availablePools);
    return rewriteValidationError(next, availableModels, availablePools) === null ? next : null;
  };
  const suggestion = suggestionFor(rewriteNow);
  const shownRewrite = suggestion ?? rewriteDraft;
  const summaryNote = SUMMARY_NOTES[modeOf(shownRewrite)];

  const [busy, setBusy] = useState(false);

  const stored = parseRules(rules);
  const composed = composeRules(draft);
  const textChanged = composed !== composeRules(stored);
  const rewriteChanged = rewriteTouched(rewriteNow);
  const hasChanges = textChanged || rewriteChanged;
  const rewriteIssue = rewriteValidationError(rewriteDraft, availableModels, availablePools);
  const rewriteBlocked = rewriteChanged && rewriteDraft.enabled && rewriteIssue !== null;

  const save = async () => {
    if (rewriteBlocked) return;
    setBusy(true);
    try {
      let sentRewrite: InboxRewriteConfig | undefined;
      if (rewriteChanged) {
        sentRewrite = rewriteDraft.enabled
          ? rewriteDraft
          : withMode(filledRewrite, 'off', rewriteNow, availableModels, availablePools);
      } else if (suggestion && !textChanged) {
        // Saving rules text never turns on summaries the person did not touch.
        sentRewrite = suggestion;
      }
      const resort = !!onSaved && textChanged;
      const opts: SaveRulesOptions = {};
      if (resort) opts.reread = false;
      if (sentRewrite) {
        opts.rewrite = sentRewrite;
        opts.expected_rewrite = filledRewrite;
        if (rewriteNow.unset) opts.expected_rewrite_unset = true;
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
        const savedUnset = saved.rewrite_unset === true;
        const nextModels = saved.rewrite_models ?? activeModels;
        const nextPools = saved.rewrite_pools ?? activePools;
        setRewriteState((prev) => {
          if (prev.newest && prev.newest.order > order) return prev;
          return {
            newest: { rewrite: savedRewrite, unset: savedUnset, models: nextModels, pools: nextPools, order },
            filled: savedRewrite,
            unset: savedUnset,
            draft: savedRewrite,
          };
        });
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

  /** Edits what is drawn, so changing a suggestion's pool or model takes the suggestion. */
  const updateRewriteDraft = (updater: (prev: InboxRewriteConfig) => InboxRewriteConfig) => {
    setRewriteState((state) => ({ ...state, draft: updater(suggestionFor(state) ?? state.draft) }));
  };

  const handleModeChange = (mode: SummaryMode) => {
    setRewriteState((state) => ({
      ...state,
      draft: withMode(chosenIn(state), mode, state, availableModels, availablePools),
    }));
  };

  const handlePoolChange = (pool: string) => {
    setRewriteState((state) => {
      const prev = suggestionFor(state) ?? state.draft;
      if (!prev.enabled) return state;
      const compat = compatibleModelsFor(pool, availableModels);
      const prevModelObj = compat.find((m) => m.id === prev.model);
      const savedPlanModel =
        pool === CLAUDE_PLAN_POOL_ID &&
        state.filled.pool === CLAUDE_PLAN_POOL_ID &&
        compat.some((m) => m.id === state.filled.model)
          ? state.filled.model
          : '';
      let model: string;
      if (!prevModelObj) {
        model = savedPlanModel || defaultModelFor(pool, compat);
      } else if (pool === CLAUDE_PLAN_POOL_ID && prev.pool !== CLAUDE_PLAN_POOL_ID && !savedPlanModel) {
        const preferred = preferredClaudePlanModel(compat);
        const prevCompat = compatibleModelsFor(prev.pool, availableModels);
        model =
          preferred &&
          planRuntimeOf(prevModelObj) === 'claude' &&
          prev.model === defaultModelFor(prev.pool, prevCompat)
            ? preferred
            : prev.model;
      } else {
        model = prev.model;
      }
      return { ...state, draft: { ...prev, pool, model } };
    });
  };

  const handleModelChange = (model: string) => {
    updateRewriteDraft((prev) => (prev.enabled ? { ...prev, model } : prev));
  };

  const rewriteUnavailable = !knownRewrite && readRewrite === undefined && (rewriteLoading || rewriteError);
  const selectedPool = availablePools.find((p) => p.id === shownRewrite.pool);
  const isPlanPool = selectedPool?.id === CLAUDE_PLAN_POOL_ID;
  const visibleModels = selectedPool ? compatibleModelsFor(selectedPool.id, availableModels) : [];
  const poolOptions = toPoolSelectOptions(availablePools);
  const modelOptions = toSelectOptions(visibleModels);
  const modelPlaceholder =
    visibleModels.length === 0
      ? availableModels.length === 0
        ? 'No models available'
        : !selectedPool
          ? 'Choose a pool first'
          : 'No compatible models'
      : 'Choose a model';

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Inbox rules"
      description="Say what to prioritize, deprioritize, or hide. High-confidence hidden emails may be archived in Gmail and hidden threads marked done. Tasks stay open."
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
          <Button variant="primary" busy={busy} disabled={(!hasChanges && !suggestion) || rewriteBlocked} onClick={() => void save()}>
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
          <div className="ibx-rewrite-mode">
            <Select
              label="Summaries"
              options={SUMMARY_MODES}
              value={rewriteUnavailable ? null : modeOf(shownRewrite)}
              placeholder={rewriteError ? 'Unavailable' : 'Loading…'}
              disabled={busy || rewriteUnavailable}
              onValueChange={handleModeChange}
            />
            {summaryNote && <p className="ibx-rewrite-note">{summaryNote}</p>}
            {suggestion && (
              <p className="ibx-rewrite-note" role="status">
                {textChanged ? 'Saving your rules leaves summaries off.' : 'Not on yet. Save to turn on.'}
              </p>
            )}
            {rewriteError && !knownRewrite && readRewrite === undefined && (
              <p className="ibx-rewrite-err" role="alert">
                Couldn’t load summary settings.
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
          {shownRewrite.enabled && (
            <>
              <div className="ibx-rewrite-fields">
                <Select
                  label="Pool"
                  options={poolOptions}
                  value={poolOptions.some((o) => o.value === shownRewrite.pool) ? shownRewrite.pool : null}
                  placeholder={poolOptions.length === 0 ? 'No pools available' : 'Choose a pool'}
                  disabled={busy || poolOptions.length === 0}
                  onValueChange={handlePoolChange}
                />
                {isPlanPool ? (
                  <PlanModelField
                    models={visibleModels}
                    value={shownRewrite.model}
                    placeholder={modelPlaceholder}
                    disabled={busy || visibleModels.length === 0}
                    sheetOpen={open}
                    onValueChange={handleModelChange}
                  />
                ) : (
                  <Select
                    label="Model"
                    options={modelOptions}
                    value={modelOptions.some((o) => o.value === shownRewrite.model) ? shownRewrite.model : null}
                    placeholder={modelPlaceholder}
                    disabled={busy || modelOptions.length === 0}
                    onValueChange={handleModelChange}
                  />
                )}
              </div>
              {shownRewrite.pool === CLAUDE_PLAN_POOL_ID && (
                <p className="ibx-rewrite-note">{PERSONAL_PLAN_NOTE}</p>
              )}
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
