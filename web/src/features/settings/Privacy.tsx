import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { configQuery, selfHosted } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Facts } from '@/kit/LabelValue';
import { Section } from '@/pagekinds';
import { Line, SwitchLine, Verb, act } from './parts';
import { suggestionsQuery, usageCountQuery } from './queries';

/** What keeps the count off from outside this page, by the server's `off_by`; "setting" is the switch itself. */
const HELD_OFF: Record<string, string> = {
  demo: 'Off in demo mode',
  TICO_REHEARSAL: 'Off on a rehearsal copy',
  TICO_TELEMETRY: 'Kept off by TICO_TELEMETRY on the server',
  DO_NOT_TRACK: 'Kept off by DO_NOT_TRACK on the server',
  TICO_UPDATE_CHECK: 'Kept off by TICO_UPDATE_CHECK on the server',
};

const ASKS = {
  reset: {
    title: 'Reset install ID?',
    description: 'A new random ID replaces this one. Earlier counts can no longer be linked to this install.',
    verb: 'Reset ID',
    run: () => act('settings.resetInstallId', {}),
  },
  share: {
    title: 'Share stats for suggestions?',
    description: 'Sends counts only, such as how many agents and open tasks you have, to Tico. Never names or message text.',
    verb: 'Share',
    run: () => act('settings.suggestionPrivacy', { field: 'share_stats_for_suggestions', on: true }),
  },
};

/** What this server sends Tico, for the owner alone (PRIVACY.md): the anonymous install count, and the counts behind
    suggestions where Tico Gateway can take them. A read that fails draws nothing: the switches must never guess. */
export function Privacy() {
  const own = selfHosted(useQuery(configQuery).data);
  const { data: count } = useQuery({ ...usageCountQuery, retry: false });
  const { data: ideas } = useQuery({ ...suggestionsQuery, retry: false });
  // The question stays while its dialog closes.
  const [ask, setAsk] = useState(ASKS.reset);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  if (typeof count?.enabled !== 'boolean') return null;
  const heldOff = !!count.off_by && count.off_by !== 'setting';
  const open = (question: typeof ask) => {
    setAsk(question);
    setAsking(true);
  };
  return (
    <Section name="Privacy" target="setting:privacy">
      {/* A self-run server sends nothing until its owner has seen this. */}
      {own && count.enabled && !count.notice && (
        <p className="set-cmd-note" role="status">
          Tico counts installs anonymously: no names, no content. Nothing is sent until you press OK.{' '}
          <Verb onClick={() => void act('settings.usageNotice', {})}>OK</Verb>
        </p>
      )}
      <Facts label="Privacy">
        <SwitchLine
          label="Help count active installs"
          target="setting:usage-count"
          wrap
          checked={count.enabled}
          disabled={heldOff}
          detail={heldOff ? (HELD_OFF[count.off_by] ?? 'Kept off by the server') : undefined}
          onChange={(on) => void act('settings.usageCount', { on })}
        />
        {count.install_id && (
          <Line label="Install ID">
            <code className="fs-code">{count.install_id}</code>
            <Verb onClick={() => open(ASKS.reset)}>Reset ID</Verb>
          </Line>
        )}
        {ideas?.available === true && (
          <SwitchLine
            label="Share stats for suggestions"
            target="setting:share_stats_for_suggestions"
            wrap
            checked={ideas.share_stats_for_suggestions}
            onChange={(on) => (on ? open(ASKS.share) : void act('settings.suggestionPrivacy', { field: 'share_stats_for_suggestions', on }))}
          />
        )}
        {ideas?.available === true && ideas.share_stats_for_suggestions && (
          <SwitchLine
            label="Report suggestion outcomes"
            target="setting:report_suggestion_outcomes"
            wrap
            checked={ideas.report_suggestion_outcomes}
            onChange={(on) => void act('settings.suggestionPrivacy', { field: 'report_suggestion_outcomes', on })}
          />
        )}
      </Facts>
      <Dialog
        open={asking}
        onOpenChange={(o) => !busy && setAsking(o)}
        alert
        title={ask.title}
        description={ask.description}
        actions={
          <>
            <Button variant="quiet" disabled={busy} onClick={() => setAsking(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              busy={busy}
              onClick={async () => {
                setBusy(true);
                await ask.run();
                setBusy(false);
                setAsking(false);
              }}
            >
              {ask.verb}
            </Button>
          </>
        }
      />
    </Section>
  );
}
