import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { invalidateLimits, saveLimit, type LimitMoneyRow, type LimitPaceRow, type LimitPatchBody, type LimitsCatalog } from './queries';

export type DrawerEdit =
  | { kind: 'money'; row: LimitMoneyRow; initialPeriod?: string }
  | { kind: 'pace'; row: LimitPaceRow }
  | { kind: 'runaway'; scopeKind: 'company' | 'bot'; scopeId: string; scopeLabel: string }
  | { kind: 'task_cap'; sender?: string; receiver?: string; current?: number | null };

interface Props {
  edit: DrawerEdit;
  catalog: LimitsCatalog;
  currentScope?: string;
  people: { actor: string; name: string }[];
  onClose: () => void;
}

const PERIOD_META: Record<string, { label: string; reset: string }> = {
  monthly: { label: 'Month', reset: 'Resets on the 1st of each UTC month.' },
  daily: { label: 'Day', reset: 'Resets at 00:00 UTC each day.' },
  weekly: { label: 'Week', reset: 'Resets Monday 00:00 UTC.' },
  per_30m: { label: '30 min', reset: 'Resets every UTC half-hour (:00 and :30).' },
  hourly: { label: 'Hour', reset: 'Resets at the top of each UTC hour.' },
};

export function LimitDrawer({ edit, catalog, currentScope, people, onClose }: Props) {
  const [busy, setBusy] = useState(false);

  // Money editor state
  const initPeriod =
    edit.kind === 'money'
      ? edit.initialPeriod && edit.row.supported_periods.includes(edit.initialPeriod)
        ? edit.initialPeriod
        : (edit.row.periods.find((p) => p.period === 'monthly' && p.cap_usd != null)?.period ??
          edit.row.periods.find((p) => p.cap_usd != null)?.period ??
          (edit.row.supported_periods.includes('monthly') ? 'monthly' : undefined) ??
          edit.row.periods[0]?.period ??
          edit.row.supported_periods[0] ??
          'monthly')
      : 'monthly';
  const [period, setPeriod] = useState<string>(initPeriod);
  const currentPeriodObj =
    edit.kind === 'money' ? edit.row.periods.find((p) => p.period === period) : undefined;
  const initAmount =
    edit.kind === 'money'
      ? currentPeriodObj?.cap_usd != null
        ? String(currentPeriodObj.cap_usd)
        : edit.row.cap_usd != null && period === (edit.row.periods[0]?.period ?? 'monthly')
          ? String(edit.row.cap_usd)
          : ''
      : '';
  const isAlerts = edit.kind === 'money' && (edit.row.target === 'alerts_company' || edit.row.target === 'alerts_me');
  const isLetters = edit.kind === 'money' && edit.row.target === 'letters_monthly';
  const isDecide = edit.kind === 'money' && edit.row.target === 'decide_monthly';
  const isAgentCap = edit.kind === 'money' && edit.row.target === 'ai_agent';
  const maxAlerts = edit.kind === 'money' && edit.row.target === 'alerts_me' ? 10_000 : 100_000;
  const [amount, setAmount] = useState(initAmount);
  const [noLimit, setNoLimit] = useState(edit.kind === 'money' ? !isAlerts && !isAgentCap && initAmount === '' : false);

  // Pace override editor state
  const paceWindows = edit.kind === 'pace' ? (edit.row.windows ?? []) : [];
  const initPaceWin = paceWindows[0]?.window ?? 'min';
  const [paceWindow, setPaceWindow] = useState<string>(initPaceWin);
  const currentPaceWin = paceWindows.find((w) => w.window === paceWindow) ?? paceWindows[0];
  const [paceCount, setPaceCount] = useState<string>(
    currentPaceWin && currentPaceWin.ceiling > 0 ? String(currentPaceWin.ceiling) : '',
  );
  const [noLimitPace, setNoLimitPace] = useState<boolean>(
    edit.kind === 'pace' ? (currentPaceWin?.ceiling ?? 1) === 0 : false,
  );

  // Runaway editor state — snapshot safety values & revision once when the drawer opens
  // so a background refetch cannot silently bypass expected_revision conflict protection.
  const [baseSafety] = useState(() => catalog.safety);
  const initHour = String(baseSafety.turns_per_hour);
  const initDay = String(baseSafety.turns_per_day);
  const [runsHour, setRunsHour] = useState(initHour);
  const [runsDay, setRunsDay] = useState(initDay);
  const [noLimitRunaway, setNoLimitRunaway] = useState(
    baseSafety.turns_per_hour === 0 && baseSafety.turns_per_day === 0,
  );

  // Task cap editor state
  const [sender, setSender] = useState(
    edit.kind === 'task_cap'
      ? (edit.sender ?? (catalog.scope.kind === 'bot' ? `bot:${catalog.scope.id}` : (catalog.scopes.agents[0] ? `bot:${catalog.scopes.agents[0].slug}` : '')))
      : '',
  );
  const [receiver, setReceiver] = useState(
    edit.kind === 'task_cap' ? (edit.receiver ?? people[0]?.actor ?? '') : '',
  );
  const [taskCount, setTaskCount] = useState(
    edit.kind === 'task_cap' && edit.current != null ? String(edit.current) : '10',
  );
  const [noLimitTask, setNoLimitTask] = useState(false);

  const onPeriodChange = (nextPeriod: string) => {
    setPeriod(nextPeriod);
    if (edit.kind === 'money') {
      const found = edit.row.periods.find((p) => p.period === nextPeriod);
      const val = found?.cap_usd != null ? String(found.cap_usd) : '';
      setAmount(val);
      setNoLimit(!isAlerts && !isAgentCap && val === '');
    }
  };

  const onPaceWindowChange = (nextWin: string) => {
    setPaceWindow(nextWin);
    const found = paceWindows.find((w) => w.window === nextWin);
    if (found) {
      setPaceCount(found.ceiling > 0 ? String(found.ceiling) : '');
      setNoLimitPace(found.ceiling === 0);
    }
  };

  const numAmount = amount.trim() === '' ? null : Number(amount);
  const paceNum = paceCount.trim() === '' ? null : Number(paceCount);
  const paceZeroWarning = edit.kind === 'pace' && !noLimitPace && paceNum === 0;
  const zeroWarning = edit.kind === 'money' && !isAlerts && !isLetters && !noLimit && numAmount === 0;
  const nonIntegerAlerts =
    edit.kind === 'money' && isAlerts && numAmount !== null && Number.isFinite(numAmount) && !Number.isInteger(numAmount);
  const runawayHourNum = runsHour.trim() === '' ? null : Number(runsHour);
  const runawayDayNum = runsDay.trim() === '' ? null : Number(runsDay);
  const isBotRunaway = edit.kind === 'runaway' && edit.scopeKind === 'bot';
  const hourChanged = edit.kind === 'runaway' && runsHour !== initHour;
  const dayChanged = edit.kind === 'runaway' && runsDay !== initDay;
  const checkHour = isBotRunaway ? hourChanged || baseSafety.origin_hour === 'own' : hourChanged;
  const checkDay = isBotRunaway ? dayChanged || baseSafety.origin_day === 'own' : dayChanged;
  const runawayZeroHour = edit.kind === 'runaway' && !noLimitRunaway && checkHour && runawayHourNum === 0;
  const runawayZeroDay = edit.kind === 'runaway' && !noLimitRunaway && checkDay && runawayDayNum === 0;

  const canSave = (() => {
    if (edit.kind === 'money') {
      if (noLimit) return !isAlerts && !isAgentCap;
      if (numAmount === null || !Number.isFinite(numAmount)) return false;
      if (isAlerts) return Number.isInteger(numAmount) && numAmount >= 0 && numAmount <= maxAlerts;
      if (isLetters) return numAmount >= 0 && numAmount <= 1_000_000;
      if (isDecide) return numAmount >= 0.01 && numAmount <= 100_000;
      return numAmount > 0;
    }
    if (edit.kind === 'pace') {
      if (noLimitPace) return true;
      return paceNum !== null && Number.isInteger(paceNum) && paceNum >= 1 && paceNum <= 100_000;
    }
    if (edit.kind === 'runaway') {
      if (noLimitRunaway) return true;
      if (!hourChanged && !dayChanged) return false;
      const hourOk = !checkHour || (runawayHourNum !== null && Number.isInteger(runawayHourNum) && runawayHourNum >= 1);
      const dayOk = !checkDay || (runawayDayNum !== null && Number.isInteger(runawayDayNum) && runawayDayNum >= 1);
      return hourOk && dayOk;
    }
    if (!sender || !receiver) return false;
    if (noLimitTask) return true;
    const n = taskCount.trim() === '' ? Number.NaN : Number(taskCount);
    return Number.isInteger(n) && n >= 0;
  })();

  const handleSave = async (useDefault = false) => {
    setBusy(true);
    try {
      let body: LimitPatchBody;
      if (edit.kind === 'money') {
        body = {
          target: edit.row.target as LimitPatchBody['target'],
          scope: currentScope ?? null,
          scope_id: edit.row.scope_id,
          period: period as LimitPatchBody['period'],
          amount_usd: useDefault || noLimit ? null : numAmount,
          no_limit: !useDefault && noLimit,
          use_default: useDefault,
        };
      } else if (edit.kind === 'pace' && edit.row.action) {
        body = {
          target: 'pace_override',
          scope: currentScope ?? null,
          scope_id: edit.row.scope_id ?? 'company',
          action: edit.row.action,
          window: (currentPaceWin?.window ?? paceWindow) as LimitPatchBody['window'],
          count: useDefault || noLimitPace ? null : Number(paceCount),
          no_limit: !useDefault && noLimitPace,
          use_default: useDefault,
          expected_revision: currentPaceWin?.revision ?? 0,
        };
      } else if (edit.kind === 'runaway') {
        if (edit.scopeKind === 'bot') {
          const sendHour = !useDefault && !noLimitRunaway && (hourChanged || baseSafety.origin_hour === 'own');
          const sendDay = !useDefault && !noLimitRunaway && (dayChanged || baseSafety.origin_day === 'own');
          body = {
            target: 'runaway_bot',
            scope: currentScope ?? null,
            scope_id: edit.scopeId,
            ...(sendHour ? { turns_per_hour: Number(runsHour) } : {}),
            ...(sendDay ? { turns_per_day: Number(runsDay) } : {}),
            no_limit: !useDefault && noLimitRunaway,
            use_default: useDefault,
            expected_revision: baseSafety.revision ?? 1,
          };
        } else {
          const sendHour = !noLimitRunaway && hourChanged;
          const sendDay = !noLimitRunaway && dayChanged;
          body = {
            target: 'runaway_default',
            scope: currentScope ?? null,
            scope_id: 'company',
            ...(sendHour ? { turns_per_hour: Number(runsHour) } : {}),
            ...(sendDay ? { turns_per_day: Number(runsDay) } : {}),
            no_limit: noLimitRunaway,
          };
        }
      } else {
        body = {
          target: 'task_cap',
          scope: currentScope ?? null,
          scope_id: sender,
          receiver,
          count: useDefault || noLimitTask ? null : Number(taskCount),
          no_limit: !useDefault && noLimitTask,
          use_default: useDefault,
        };
      }
      await saveLimit(body);
      toast({ text: useDefault ? 'Restored default' : 'Saved limit', kind: 'done' });
      onClose();
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Could not save limit';
      toast({ text: msg, kind: 'failed' });
      const status = typeof err === 'object' && err !== null && 'status' in err ? (err as { status?: number }).status : undefined;
      if (status === 409) {
        invalidateLimits();
        onClose();
      }
    } finally {
      setBusy(false);
    }
  };

  const title =
    edit.kind === 'money'
      ? `Change ${edit.row.title}`
      : edit.kind === 'pace'
        ? `Change ${edit.row.title}`
        : edit.kind === 'runaway'
          ? edit.scopeKind === 'company'
            ? 'Company-wide runaway guard default'
            : `Runaway guard for ${edit.scopeLabel}`
          : 'Tasks sent to a manager';

  const previewText = (() => {
    if (edit.kind === 'money') {
      const pmeta = PERIOD_META[period] ?? { label: period, reset: '' };
      if (noLimit) return `${edit.row.title} will have no ${pmeta.label.toLowerCase()} limit.`;
      if (isAlerts && numAmount === 0) return 'Paid phone alerts will be disabled.';
      if (isLetters && numAmount === 0) return 'Physical letters will be blocked ($0 monthly postage budget).';
      return `${edit.row.title} may spend up to $${numAmount ?? 0} per ${pmeta.label.toLowerCase()}. At the limit, it ${edit.row.behavior}. ${pmeta.reset}`;
    }
    if (edit.kind === 'pace') {
      const wlabel = (currentPaceWin?.label ?? paceWindow).toLowerCase();
      if (noLimitPace) return `${edit.row.title} will have no ${wlabel} limit. Any deferred runs waiting on it re-enter the queue.`;
      return `${edit.row.title} allows up to ${paceCount || '0'} per ${wlabel} (sliding window). Over the limit, it ${edit.row.behavior_label}.`;
    }
    if (edit.kind === 'runaway') {
      const subject = edit.scopeKind === 'company' ? 'Every agent without its own runaway limit (company-wide)' : edit.scopeLabel;
      if (noLimitRunaway) return `${subject} will not be stopped by the runaway guard.`;
      return `${subject} stops for review after ${runsHour || '0'} runs in an hour or ${runsDay || '0'} runs in a day. Queued work is kept until someone releases it.`;
    }
    if (noLimitTask) return 'Removes the daily task cap for this sender-to-manager pair.';
    return `Allows up to ${taskCount || '0'} tasks per team-local day from this sender to the chosen manager. Excess tasks are refused.`;
  })();

  const showUseDefault =
    (edit.kind === 'money' &&
      edit.row.target === 'ai_agent' &&
      (currentPeriodObj ? currentPeriodObj.origin === 'own' : edit.row.origin === 'own')) ||
    (edit.kind === 'pace' &&
      currentPaceWin != null &&
      ((edit.row.scope_id && edit.row.scope_id !== 'company' && currentPaceWin.origin === 'own') ||
        ((!edit.row.scope_id || edit.row.scope_id === 'company') && currentPaceWin.origin === 'company'))) ||
    (edit.kind === 'runaway' && edit.scopeKind === 'bot' && (baseSafety.origin_hour === 'own' || baseSafety.origin_day === 'own'));

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={title}
      actions={
        <>
          {showUseDefault && (
            <Button variant="quiet" disabled={busy} onClick={() => void handleSave(true)}>
              Use default
            </Button>
          )}
          <Button variant="quiet" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" busy={busy} disabled={!canSave} onClick={() => void handleSave(false)}>
            Save
          </Button>
        </>
      }
    >
      <div className="lim-drawer-fields">
        {edit.kind === 'money' && (
          <>
            {edit.row.supported_periods.length > 1 && (
              <div>
                <div className="lim-meta" style={{ marginBottom: 6 }}>
                  Window (UTC calendar)
                </div>
                <Segmented
                  label="Window"
                  options={edit.row.supported_periods.map((p) => ({
                    value: p,
                    label: PERIOD_META[p]?.label ?? p,
                  }))}
                  value={period}
                  onValueChange={onPeriodChange}
                />
              </div>
            )}
            <Field
              label={
                isAlerts
                  ? 'Whole dollars a month (0 disables paid alerts)'
                  : isLetters
                    ? 'Dollars a month (0 blocks postage)'
                    : `Dollars per ${(PERIOD_META[period]?.label ?? period).toLowerCase()}`
              }
              type="number"
              value={noLimit ? '' : amount}
              disabled={noLimit}
              onValueChange={setAmount}
              error={
                zeroWarning
                  ? 'Use No limit instead'
                  : nonIntegerAlerts
                    ? 'Whole dollars only'
                    : undefined
              }
              autoFocus
            />
            {!isAlerts && !isAgentCap && (
              <div className="lim-switch-row">
                <Switch label="No limit" checked={noLimit} onCheckedChange={setNoLimit} />
              </div>
            )}
          </>
        )}

        {edit.kind === 'pace' && (
          <>
            {paceWindows.length > 1 && (
              <div>
                <div className="lim-meta" style={{ marginBottom: 6 }}>
                  Window (sliding)
                </div>
                <Segmented
                  label="Window"
                  options={paceWindows.map((w) => ({ value: w.window, label: w.label }))}
                  value={paceWindow}
                  onValueChange={onPaceWindowChange}
                />
              </div>
            )}
            <Field
              label={`Maximum per ${(currentPaceWin?.label ?? paceWindow).toLowerCase()}`}
              type="number"
              value={noLimitPace ? '' : paceCount}
              disabled={noLimitPace}
              onValueChange={setPaceCount}
              error={paceZeroWarning ? 'Use No limit instead' : undefined}
              autoFocus
            />
            <div className="lim-switch-row">
              <Switch label="No limit" checked={noLimitPace} onCheckedChange={setNoLimitPace} />
            </div>
          </>
        )}

        {edit.kind === 'runaway' && (
          <>
            <Field
              label="Runs per hour (sliding window)"
              type="number"
              value={noLimitRunaway ? '' : runsHour}
              disabled={noLimitRunaway}
              onValueChange={setRunsHour}
              error={runawayZeroHour ? 'Use No limit instead' : undefined}
              autoFocus
            />
            <Field
              label="Runs per day (sliding window)"
              type="number"
              value={noLimitRunaway ? '' : runsDay}
              disabled={noLimitRunaway}
              onValueChange={setRunsDay}
              error={runawayZeroDay ? 'Use No limit instead' : undefined}
            />
            <div className="lim-switch-row">
              <Switch label="No limit" checked={noLimitRunaway} onCheckedChange={setNoLimitRunaway} />
            </div>
          </>
        )}

        {edit.kind === 'task_cap' && (
          <>
            <Select
              label="From agent"
              value={sender || null}
              options={catalog.scopes.agents.map((a) => ({ value: `bot:${a.slug}`, label: a.name }))}
              onValueChange={setSender}
            />
            <Select
              label="To manager"
              value={receiver || null}
              options={[
                ...people.map((p) => ({ value: p.actor, label: p.name })),
                ...catalog.scopes.agents.map((a) => ({ value: `bot:${a.slug}`, label: a.name })),
              ]}
              onValueChange={setReceiver}
            />
            <Field
              label="Tasks per team-local day"
              type="number"
              value={noLimitTask ? '' : taskCount}
              disabled={noLimitTask}
              onValueChange={setTaskCount}
            />
            <div className="lim-switch-row">
              <Switch label="No limit" checked={noLimitTask} onCheckedChange={setNoLimitTask} />
            </div>
          </>
        )}

        <div className="lim-preview">{previewText}</div>
      </div>
    </Dialog>
  );
}
