import { useQuery } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useState } from 'react';
import { run } from '@/actions/run';
import { agentsQuery, computerStarts, computersQuery, machineLabel, modelName, whoHref, type AgentRow, type Computer } from '@/features/team/routing';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { Link } from '@/kit/Link';
import { Select } from '@/kit/Select';
import { modelsQuery, poolsQuery } from './queries';
import { ComputerTurnLimit } from './ComputerTurnLimit';
import { Segmented } from '@/kit/Segmented';
import { toast } from '@/kit/Toast';
// The Settings kind has no panel prop (List and Record do); the slot itself draws it beside the page.
import { PanelSlot, SidePanel } from '@/pagekinds';
import { Line, SwitchLine, act, useAdmin, useAgentFaces } from './parts';

type Mode = 'off' | 'view' | 'control';
const SCREEN: { value: Mode; label: string }[] = [
  { value: 'off', label: 'Off' },
  { value: 'view', label: 'View' },
  { value: 'control', label: 'Control' },
];

export function computerState(c: Pick<Computer, 'online' | 'restarting' | 'turns_at_once'>): string {
  const state = c.restarting ? 'Restarting' : c.online ? 'Online' : 'Offline';
  return c.turns_at_once === 0 ? (state === 'Online' ? 'Paused' : `Paused · ${state}`) : state;
}

export function computerKind(c: Computer): string {
  if (c.overflow) return 'Overflow';
  if (!c.cloud_machine) return 'Your computer';
  return c.cloud_machine.shared ? 'Tico machine' : 'Tico machine (dedicated)';
}

function Membership({ computer }: { computer: Computer }) {
  const { data } = useQuery(poolsQuery);
  if (!data?.length) return null;
  const current = data.find((p) => p.members.some((m) => m.runner_id === computer.id));
  const draining = current?.members.find((m) => m.runner_id === computer.id)?.draining;
  const change = (pool: string) => pool
    ? act('settings.addPoolMember', { pool, computer: computer.id })
    : act('settings.removePoolMember', { pool: current?.id, computer: computer.id });
  return (
    <>
      <Line label="Pool">
        <Select label="Pool" labelHidden look="quiet" value={current?.id ?? ''}
          options={[{ value: '', label: 'None (standalone)' }, ...data.map((p) => ({
            value: p.id, label: p.name, disabled: !!current && current.id !== p.id,
          }))]} onValueChange={(pool) => void change(pool)} />
        {current && draining && <><span>Draining</span><Button onClick={() => void change(current.id)}>Cancel drain</Button></>}
      </Line>
      {current && !draining && (
        <p className="row-sub cpool-note">Remove from this Pool before joining another. Assigned agents drain first.</p>
      )}
    </>
  );
}

/** The roster limits assignments to agents the viewer may see, including those they may see but not read. */
export function agentsOnComputer(c: Computer, roster: AgentRow[]): AgentRow[] {
  const assigned = c.bots;
  return roster.filter((r) => assigned ? assigned.includes(r.id) : r.machine?.runner_id === c.id);
}

/**
 * A computer opened beside the agents list or Settings › Computers (settings.js fleet panel): its facts, its agents,
 * the screen setting, Restart, Rename and Remove. Restart stops running turns, which go back in the queue (POST …/restart).
 */
export function ComputerPanel({ id, onClose }: { id: string; onClose: () => void }) {
  const router = useRouter();
  const computers = useQuery(computersQuery);
  const roster = useQuery(agentsQuery);
  const agents = useAgentFaces();
  const admin = useAdmin();
  // Tico models are offered only to a company already on them.
  const ticoModels = !!useQuery(modelsQuery).data?.models.some((m) => m.provider === 'tico' && m.served);
  const [asking, setAsking] = useState<'restart' | 'rename' | 'remove' | null>(null);
  const c = computers.data?.find((x) => x.id === id);
  const [name, setName] = useState(c?.label ?? '');
  if (!c || c.revoked_at) return null;
  const label = machineLabel(c.label || c.id);
  const manage = c.may_manage !== false;
  const on = agentsOnComputer(c, roster.data ?? []);
  const autoOverflow = !!c.overflow;
  const restart = async () => {
    setAsking(null);
    const r = await run('computers.restart', { id: c.id }, { via: 'click' });
    if (r.ok && r.did) toast({ text: r.did, kind: 'done' });
  };
  const remove = async () => {
    setAsking(null);
    const { pathname } = router.latestLocation;
    if (await act('settings.removeComputer', { computer: c.id })) {
      const current = router.latestLocation;
      if (current.pathname === pathname && (current.search.open === c.id || current.search.open === `computer:${c.id}`)) onClose();
    }
  };
  const cancel = (
    <Button variant="quiet" onClick={() => setAsking(null)}>
      Cancel
    </Button>
  );
  return (
    <PanelSlot>
      <SidePanel
        title={label}
        target={`computer:${c.id}`}
        lead={<Icon name="computer" />}
        onClose={onClose}
        className="cp"
        foot={
          manage && (
            <>
              <Button disabled={!!c.restarting} onClick={() => setAsking('restart')}>
                Restart
              </Button>
              {admin && !autoOverflow && (
                <Button
                  variant="quiet"
                  onClick={() => {
                    setName(c.label ?? '');
                    setAsking('rename');
                  }}
                >
                  Rename
                </Button>
              )}
              <Button variant="quiet" onClick={() => setAsking('remove')}>
                Remove
              </Button>
            </>
          )
        }
      >
        <div className="rail-sec">
          <Facts label={label}>
            <LabelValue label="State">{computerState(c)}</LabelValue>
            <LabelValue label="Kind">{computerKind(c)}</LabelValue>
            <ComputerTurnLimit computer={c} admin={admin} />
            {admin && !autoOverflow && (!c.cloud_machine || c.cloud_machine.shared) && <Membership computer={c} />}
            {c.cloud_machine?.size && <LabelValue label="Size">{c.cloud_machine.size}</LabelValue>}
            {c.cloud_machine?.placement && <LabelValue label="Place">{c.cloud_machine.placement}</LabelValue>}
            {c.platform && <LabelValue label="Platform">{c.platform}</LabelValue>}
            {c.version && <LabelValue label="Version">{c.version}</LabelValue>}
            {c.update?.through && <LabelValue label="Update">{c.update.label}</LabelValue>}
            <LabelValue label="Starts">{computerStarts(c) === 'not_reported' ? 'Not reported' : c.update?.starts_label}</LabelValue>
            {c.screen_available && (
              <Line label="Screen">
                <Segmented
                  label="Screen"
                  options={SCREEN}
                  value={(c.screen as Mode | undefined) ?? 'off'}
                  disabled={!manage}
                  onValueChange={(mode) => void act('computers.setScreen', { computer: c.id, mode })}
                />
              </Line>
            )}
            {(c.gateway_fallback || (c.gateway_fallback === false && ticoModels)) && (
              <SwitchLine
                label="Fall back to Tico models"
                checked={c.gateway_fallback}
                disabled={!admin}
                onChange={(v) => void act('settings.gatewayFallback', { computer: c.id, on: v })}
              />
            )}
          </Facts>
        </div>
        <div className="rail-sec">
          <h3>
            {autoOverflow ? 'Visiting agents' : 'Agents'}
            <span className="cp-n">{on.length}</span>
          </h3>
          {on.length === 0 ? (
            <div className="row is-off">
              <span className="row-title">{autoOverflow ? 'No visiting agents' : 'No agents yet'}</span>
            </div>
          ) : (
            on.map((r) => {
              const a = agents.find((x) => x.slug === r.slug);
              const who = a?.name ?? r.display_name ?? r.slug;
              return (
                <Link key={r.slug} className="row cp-agent" href={a ? whoHref(a) : `/team/${encodeURIComponent(r.slug)}`} title={who}>
                  <Avatar kind="agent" name={who} hue={a?.hue} decorative />
                  <span className="row-title">{who}</span>
                  <span className="row-cell">{modelName(r.resolved_model_label ?? r.resolved_model ?? r.model).replace(/^Claude /, '')}</span>
                </Link>
              );
            })
          )}
        </div>
      </SidePanel>
      <Dialog
        open={asking === 'restart'}
        onOpenChange={(o) => !o && setAsking(null)}
        title={`Restart ${label}?`}
        description="Its agents stop their turns and start again in about a minute."
        actions={
          <>
            {cancel}
            <Button variant="primary" onClick={() => restart()}>
              Restart
            </Button>
          </>
        }
      />
      <Dialog
        open={asking === 'rename'}
        onOpenChange={(o) => !o && setAsking(null)}
        title="Rename computer"
        actions={
          <>
            {cancel}
            <Button
              variant="primary"
              disabled={!name.trim()}
              onClick={async () => {
                if (await act('settings.nameComputer', { computer: c.id, name: name.trim() })) setAsking(null);
              }}
            >
              Rename
            </Button>
          </>
        }
      >
        <Field label="Name" value={name} onValueChange={setName} autoFocus />
      </Dialog>
      <Dialog
        open={asking === 'remove'}
        onOpenChange={(o) => !o && setAsking(null)}
        alert
        title={`Remove ${label}?`}
        description="Move any active agents to another computer first. This computer stops taking work as soon as it is removed."
        actions={
          <>
            {cancel}
            <Button variant="primary" onClick={() => remove()}>
              Remove
            </Button>
          </>
        }
      />
    </PanelSlot>
  );
}
