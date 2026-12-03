import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type { ModuleBlocker, ModuleWarning } from '@/api/schema';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { Section } from '@/pagekinds';
import { acknowledge, freezeCards, modulesQuery, setModule, type FreezeOutcome, type ModuleView } from './queries';
import './modules.css';

/* Settings > Modules: Finance on, turning off, ready or off (A-6). Turning off starts a fence (new payments, cards and
   bill schedules are refused) and lists what still has to settle first; each blocker links to where it is resolved,
   and cards and the Gateway key are resolved here. Once nothing is open the owner confirms, and the next restart
   checks once more and turns Finance off; a blocker that came back keeps it turning off. Turning it back on catches
   up at the next restart. Owners and admins only, as the module's state is. */

const PHASE: Record<ModuleView['phase'], string> = { on: 'On', turning_off: 'Turning off', ready: 'Ready', off: 'Off' };

const STOPS = [
  'Bank and books sync, card limits and Finance workers',
  'New payments, transfers, cards and bill schedules',
  'Finance actions for agents and rules',
];
const KEPT = [
  'Every ledger, payment, bill, card and budget row, unchanged',
  'Bank webhooks and events received while off, applied on turning back on',
  'Holds are released; money already sent stays sent',
];
const VM_CAPS = "Per-ticket VM caps are Core's: a ticket's VM-minutes cap still refuses runs with Finance off.";

type CardItem = { id: string; label: string; kept: boolean };
type KeyItem = { id: string; state: string; kept: boolean };

const cardsOf = (b: ModuleBlocker): CardItem[] => (b.items ?? []) as CardItem[];
const keyOf = (b: ModuleBlocker): KeyItem | undefined => (b.items ?? [])[0] as KeyItem | undefined;

export function ModulesSettings() {
  const modules = useQuery(modulesQuery);
  const finance = modules.data?.find((m) => m.id === 'finance');
  if (!finance) return null;
  return <FinanceModule module={finance} />;
}

function FinanceModule({ module: m }: { module: ModuleView }) {
  const [sheet, setSheet] = useState(false);
  const turning = m.state === 'turning_off';
  const running = m.running !== 'off';
  return (
    <Section name="Modules" target="setting:modules">
      {turning && (
        <div className="mod-banner" role="status">
          <span>
            {m.off_at_restart
              ? 'Finance turns off at the next restart, if nothing has reopened by then.'
              : 'Finance is being turned off: new money obligations are refused until it is off or this is cancelled.'}
          </span>
          <Button onClick={() => setModule('finance', { state: 'on' })}>Cancel</Button>
        </div>
      )}
      <div className="mod-card">
        <div className="mod-head">
          <strong>Finance</strong>
          <Pill flag={m.phase !== 'on'}>{PHASE[m.phase]}</Pill>
        </div>
        <p className="mod-note">Banking, cards, bills, budgets and books.</p>
        <div className="mod-lists">
          <div>
            <h4>What stops</h4>
            <ul>
              {STOPS.map((s) => (
                <li key={s}>{s}</li>
              ))}
            </ul>
          </div>
          <div>
            <h4>What is kept</h4>
            <ul>
              {KEPT.map((s) => (
                <li key={s}>{s}</li>
              ))}
            </ul>
          </div>
        </div>
        <p className="mod-note">{VM_CAPS}</p>
        <div className="mod-actions">
          {m.state === 'on' && <Button onClick={() => setSheet(true)}>Turn off</Button>}
          {turning && <Button onClick={() => setSheet(true)}>See blockers</Button>}
          {m.state === 'off' && <Button onClick={() => setModule('finance', { state: 'on' })}>Turn on</Button>}
          {m.state === 'on' && !running && <span className="mod-note">Turns on at restart</span>}
          {m.state === 'off' && running && <span className="mod-note">Turns off at restart</span>}
        </div>
      </div>
      <TurnOffSheet module={m} open={sheet} onOpenChange={setSheet} />
    </Section>
  );
}

function TurnOffSheet({ module: m, open, onOpenChange }: { module: ModuleView; open: boolean; onOpenChange: (open: boolean) => void }) {
  // Read again while open, so a blocker resolved elsewhere (a payment the bank settled) leaves the list.
  useQuery({ ...modulesQuery, enabled: open, refetchInterval: open ? 5000 : false });
  const turning = m.state === 'turning_off';
  const { blockers, warnings, checked } = m.readiness;
  // A blocker kept by an owner counts 0 but stays listed while turning off, so the keep can be taken back.
  const kept = (b: ModuleBlocker) => (b.id === 'cards' ? cardsOf(b).some((x) => x.kept) : b.id === 'gateway_key' && !!keyOf(b)?.kept);
  const open_ = blockers.filter((b) => b.count > 0 || (turning && kept(b)));
  const ready = m.phase === 'ready';
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Turn Finance off"
      description={
        turning
          ? 'New money obligations are refused. Resolve what is open, then confirm: Finance turns off at the next restart.'
          : 'Turning off refuses new money obligations at once. Finance turns off at a restart once nothing below is open.'
      }
      actions={
        <>
          <Button onClick={() => onOpenChange(false)}>Close</Button>
          {!turning && (
            <Button variant="primary" onClick={() => setModule('finance', { state: 'turning_off' })}>
              Start turn-off
            </Button>
          )}
          {turning && !m.off_at_restart && (
            <Button variant="primary" disabled={!ready} onClick={() => setModule('finance', { off_at_restart: true })}>
              Confirm turn-off
            </Button>
          )}
          {turning && m.off_at_restart && <Button onClick={() => setModule('finance', { off_at_restart: false })}>Undo confirm</Button>}
        </>
      }
    >
      {!checked && <p className="mod-note">Not checked: Finance is not running.</p>}
      {checked && open_.length === 0 && <p className="mod-note">Nothing open. Finance can turn off at the next restart.</p>}
      {open_.length > 0 && (
        <ul className="mod-blockers" aria-label="Blockers">
          {open_.map((b) => (
            <BlockerRow key={b.id} blocker={b} turning={turning} />
          ))}
        </ul>
      )}
      {warnings.length > 0 && (
        <ul className="mod-blockers" aria-label="Warnings">
          {warnings.map((w) => (
            <WarningRow key={w.id} warning={w} />
          ))}
        </ul>
      )}
    </Dialog>
  );
}

/** Why a card's freeze did not freeze it, in a few words. */
const notFrozen = (o: FreezeOutcome) => o.reason || (o.status === 'needs_approval' ? 'waiting on an OK' : o.status);

function BlockerRow({ blocker: b, turning }: { blocker: ModuleBlocker; turning: boolean }) {
  const key = b.id === 'gateway_key' ? keyOf(b) : undefined;
  // The cards the last Freeze all left active, each with why: the list read again may still show them.
  const [left, setLeft] = useState<string[]>([]);
  const freezeAll = async () => {
    const cards = cardsOf(b);
    const outcomes = await freezeCards();
    setLeft(
      Object.entries(outcomes)
        .filter(([, o]) => o.status !== 'committed')
        .map(([id, o]) => `${cards.find((card) => card.id === id)?.label ?? 'A card'}: ${notFrozen(o)}`),
    );
  };
  return (
    <li className="mod-blocker">
      <div className="mod-head">
        <span>{b.label}</span>
        <Pill flag={b.count > 0}>{b.count}</Pill>
        <Link href={b.resolve}>Resolve</Link>
      </div>
      {b.note && <p className="mod-note">{b.note}</p>}
      {turning && b.id === 'cards' && (
        <>
          <div className="mod-actions">
            <Button onClick={freezeAll}>Freeze all</Button>
          </div>
          {left.length > 0 && (
            <ul className="mod-items" role="alert" aria-label="Not frozen">
              {left.map((line) => (
                <li key={line}>Not frozen, {line}</li>
              ))}
            </ul>
          )}
          <ul className="mod-items">
            {cardsOf(b).map((card) => (
              <li key={card.id} className="mod-head">
                <span>{card.label}</span>
                {card.kept && <Pill>Kept active</Pill>}
                <Button variant="quiet" onClick={() => acknowledge({ what: 'card', card_id: card.id, keep: !card.kept })}>
                  {card.kept ? 'Undo keep' : 'Keep active'}
                </Button>
              </li>
            ))}
          </ul>
        </>
      )}
      {turning && key && (
        <div className="mod-actions">
          <Button variant="quiet" onClick={() => acknowledge({ what: 'gateway_key', keep: !key.kept })}>
            {key.kept ? 'Undo keep' : 'Keep stopped'}
          </Button>
        </div>
      )}
    </li>
  );
}

function WarningRow({ warning: w }: { warning: ModuleWarning }) {
  return (
    <li className="mod-blocker">
      <div className="mod-head">
        <span>{w.label}</span>
        <Pill>{w.count}</Pill>
        <Link href={w.resolve}>Review</Link>
      </div>
      {w.note && <p className="mod-note">{w.note}</p>}
    </li>
  );
}
