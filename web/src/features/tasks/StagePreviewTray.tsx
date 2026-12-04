import { useEffect, useId, useRef, useState } from 'react';
import { ApiError } from '@/api/client';
import type { StagePreviewAnswer } from '@/api/schema';
import { previewStage, wireWords, type StagePreviewWatchRuleDraft } from '@/features/routines/routing';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Pill } from '@/kit/Pill';

type Tried =
  | { state: 'idle' }
  | { state: 'busy'; sig: string }
  | { state: 'done'; sig: string; answer: StagePreviewAnswer }
  | { state: 'failed'; sig: string; text: string };

const SKIP_WORDS = { skips: 'Skips', runs: 'Runs', vetoed: 'Vetoed' } as const;
const EXIT_WORDS = { ready: 'Ready', not_yet: 'Not yet' } as const;
const taskCount = (n: number) => `${n} open ${n === 1 ? 'task' : 'tasks'}`;

function sanitizeReason(raw: string): string {
  const clean = raw.replace(/https?:\/\/\S+/g, '').replace(/@/g, '').replace(/\s+/g, ' ').trim();
  return clean.length > 160 ? `${clean.slice(0, 159)}…` : clean;
}

function failedWords(e: unknown): string {
  if (e instanceof ApiError && (e.status === 429 || e.code === 'spend_cap'))
    return 'The company has reached its decision model spend cap for now, so nothing was tested. Try again once the cap resets or an Admin raises it.';
  if (e instanceof ApiError && e.message) return `Couldn't test the rules: ${wireWords(e.message)}`;
  return "Couldn't test the rules. Try again.";
}

function watchPillText(
  w: NonNullable<StagePreviewAnswer['items'][number]['watch_results']>[number],
  ownerName?: string,
  managerName?: string,
): { label: string; flag: boolean } {
  if (w.result === 'fires') {
    if (w.do === 'tell_manager') return { label: managerName ? `Would wake ${managerName}` : 'Would wake manager', flag: true };
    if (w.do === 'leave_alone') return { label: 'Left alone', flag: false };
    return { label: ownerName ? `Would wake ${ownerName}` : 'Would wake owner', flag: true };
  }
  if (w.result === 'unsure') return { label: 'Unsure', flag: false };
  if (w.result === 'unavailable') return { label: 'Unavailable', flag: false };
  return { label: w.reason === 'Timer not due yet' ? 'Not due' : 'Left alone', flag: false };
}

export interface StagePreviewTrayProps {
  pipeline: string;
  stage: string;
  stageName: string;
  nextName?: string;
  ownerName?: string;
  managerName?: string;
  skip: string;
  check: string;
  watchRules: readonly StagePreviewWatchRuleDraft[];
  unsaved: boolean;
  isSide: boolean;
}

/** Unified Preview on recent tasks tray pinned above the Edit stage footer: Skip + Watch Rules + Leave on the same 5-task sample. */
export function StagePreviewTray({
  pipeline,
  stage,
  stageName,
  nextName,
  ownerName,
  managerName,
  skip,
  check,
  watchRules,
  unsaved,
  isSide,
}: StagePreviewTrayProps) {
  const [on, setOn] = useState(false);
  const [tried, setTried] = useState<Tried>({ state: 'idle' });
  const asking = useRef<AbortController | null>(null);
  const asked = useRef(0);
  const id = useId();
  const empty = !skip.trim() && !check.trim() && watchRules.length === 0;
  const sig = JSON.stringify([skip, check, watchRules, unsaved]);

  useEffect(() => () => asking.current?.abort(), [sig]);
  const stale = tried.state !== 'idle' && tried.sig !== sig;

  const run = async () => {
    asking.current?.abort();
    if (empty || isSide) return setTried({ state: 'idle' });
    const ctl = new AbortController();
    asking.current = ctl;
    const mine = ++asked.current;
    const latest = () => mine === asked.current && !ctl.signal.aborted;
    setTried({ state: 'busy', sig });
    try {
      const answer = await previewStage(pipeline, stage, { skip, check, watchRules }, ctl.signal);
      if (latest()) setTried({ state: 'done', sig, answer });
    } catch (e) {
      if (latest()) setTried({ state: 'failed', sig, text: failedWords(e) });
    }
  };

  const toggle = () => {
    const next = !on;
    setOn(next);
    if (next && !isSide) void run();
    else asking.current?.abort();
  };

  return (
    <section className={on ? 'sp-test is-open' : 'sp-test'} aria-label="Preview on recent tasks">
      <button
        type="button"
        className="sf-try"
        aria-expanded={on}
        aria-controls={id}
        onClick={toggle}
        data-target={`stage:${stage}:test`}
      >
        <Icon name="play" />
        <span>Preview on recent tasks</span>
        <Icon name="chevdown" />
      </button>
      <div id={id} className="sf-drawer" hidden={!on}>
        {on && (
          <>
            {isSide ? (
              <p className="sf-none">Preview is available for stages on the main flow.</p>
            ) : (
              <>
                {empty && <p className="sf-none">Write a skip or exit rule, or add a rule, then test.</p>}
                {!empty && unsaved && (
                  <p className="sf-none">Save gate or stage changes first to test skip eligibility against them.</p>
                )}
                {!empty && stale && (
                  <p className="sf-none">The rules changed since this test. Test again to see what they do now.</p>
                )}
                {tried.state === 'busy' && !stale && (
                  <p className="sf-none" role="status">
                    Testing on recent tasks…
                  </p>
                )}
                {tried.state === 'failed' && !stale && (
                  <p className="sf-warn" role="alert">
                    <Icon name="alert" />
                    <span>{tried.text}</span>
                  </p>
                )}
                {tried.state === 'done' && !stale && (
                  <PreviewResults
                    answer={tried.answer}
                    impact={!unsaved}
                    stageName={stageName}
                    nextName={nextName}
                    ownerName={ownerName}
                    managerName={managerName}
                  />
                )}
                {!empty && (tried.state !== 'busy' || stale) && (
                  <div className="sf-again">
                    <Button variant="quiet" onClick={() => void run()}>
                      Test again
                    </Button>
                  </div>
                )}
              </>
            )}
          </>
        )}
      </div>
    </section>
  );
}

function PreviewResults({
  answer,
  impact,
  stageName,
  nextName,
  ownerName,
  managerName,
}: {
  answer: StagePreviewAnswer;
  impact: boolean;
  stageName: string;
  nextName?: string;
  ownerName?: string;
  managerName?: string;
}) {
  const { could_skip_now: skips, could_leave_now: leaves } = answer.open_impact;
  return (
    <>
      {impact && (skips > 0 || leaves > 0) && (
        <div className="sf-warn" role="note">
          <Icon name="alert" />
          <div>
            {skips > 0 && <p>{taskCount(skips)} before {stageName || 'this stage'} could skip it when you save.</p>}
            {leaves > 0 && (
              <p>
                {`${taskCount(leaves)} in ${stageName || 'this stage'} ${leaves === 1 ? 'has' : 'have'} every hard gate met and could leave${nextName ? ` for ${nextName}` : ''} when you save.`}
              </p>
            )}
            <p className="sf-est">These are estimates: the decision model still asks about each task before it moves.</p>
          </div>
        </div>
      )}
      {answer.items.length === 0 ? (
        <p className="sf-none">No recent tasks you can read in this stage or the one before it.</p>
      ) : (
        <ul className="sf-rows">
          {answer.items.map((t) => {
            const skipWhy = t.veto_reason || t.skip_reason;
            const exitWhy = [t.exit_reason, ...t.failed_parts].filter(Boolean).join('; ');
            const watchResults = t.watch_results ?? [];
            const watchWhys = watchResults
              .filter((w) => w.reason && (w.result === 'fires' || w.result === 'unsure' || w.result === 'unavailable'))
              .map((w) => sanitizeReason(w.reason ?? ''));
            return (
              <li key={t.task_id} className="sf-row">
                <span className="sf-title">{t.title || t.task_id}</span>
                <span className="sf-verdicts">
                  {t.skip_result && (
                    <span className="sf-v">
                      <span className="sp-kind">Skip</span>
                      <Pill flag={t.skip_result === 'skips'}>
                        {t.skip_result === 'skips' && nextName
                          ? `Skips → ${nextName}`
                          : SKIP_WORDS[t.skip_result]}
                      </Pill>
                      {t.previous_skip_result && t.previous_skip_result !== t.skip_result && (
                        <span className="sf-was">was {SKIP_WORDS[t.previous_skip_result]}</span>
                      )}
                    </span>
                  )}
                  {watchResults.map((w, idx) => {
                    const pill = watchPillText(w, ownerName, managerName);
                    return (
                      <span key={`${w.rule_id}:${idx}`} className="sf-v">
                        <span className="sp-kind">Rule</span>
                        <Pill flag={pill.flag}>{pill.label}</Pill>
                      </span>
                    );
                  })}
                  {t.exit_result && (
                    <span className="sf-v">
                      <span className="sp-kind">Leave</span>
                      <Pill flag={t.exit_result === 'ready'}>
                        {t.exit_result === 'ready' && nextName
                          ? `Leaves → ${nextName}`
                          : EXIT_WORDS[t.exit_result]}
                      </Pill>
                      {t.previous_exit_result && t.previous_exit_result !== t.exit_result && (
                        <span className="sf-was">was {EXIT_WORDS[t.previous_exit_result]}</span>
                      )}
                    </span>
                  )}
                </span>
                {t.gates_met === false && <span className="sf-why">Hard gates not met yet</span>}
                {skipWhy && <span className="sf-why">{sanitizeReason(skipWhy)}</span>}
                {watchWhys.map((why, idx) => (
                  <span key={`w:${idx}`} className="sf-why">
                    {why}
                  </span>
                ))}
                {exitWhy && <span className="sf-why">{sanitizeReason(exitWhy)}</span>}
              </li>
            );
          })}
        </ul>
      )}
      {answer.truncated_or_capped && <p className="sf-none">Showing a capped sample — more tasks may exist.</p>}
    </>
  );
}
