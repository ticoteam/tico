import { useQuery } from '@tanstack/react-query';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { SidePanel } from '@/pagekinds';
import { placeMonitorsQuery, type PlaceMonitor } from '@/features/routines/exports';
import type { TaskData } from './queries';

const LEVEL_LABELS: Record<string, string> = {
  task: 'This task',
  stage: 'Stage',
  pipeline: 'Pipeline',
  company: 'Company',
  floor: 'Floor',
  system: 'System',
};

function whenWords(m: PlaceMonitor): string {
  if (m.id === 'floor:quiet-72h') return '3 days quiet';
  if (m.event === 'on_enter') return 'On enter';
  if (m.event === 'to_leave') return 'To leave';
  if (m.timer) {
    const kind = m.timer.kind ?? 'quiet';
    const hours = m.timer.hours;
    const span = typeof hours === 'number' ? `${hours} h` : '';
    if (kind === 'in_stage') return `After ${span} in stage`.trim();
    if (kind === 'waiting_person') return `After ${span} waiting on a person`.trim();
    return `After ${span} quiet`.trim();
  }
  if (m.event && m.event !== 'timer') return m.event;
  return 'On enter';
}

function doWords(m: PlaceMonitor): string {
  const doKey = m.do;
  if (m.event === 'on_enter' && doKey === 'move_forward') return 'Skip';
  if (doKey === 'move_forward') return 'Move forward';
  if (doKey === 'ask_person') return 'Ask a person';
  if (doKey === 'block') return 'Block';
  if (doKey === 'escalate') return 'Escalate';
  if (doKey === 'warn') return 'Ask: block or not';
  if (doKey === 'tell_manager') return 'Wake manager';
  if (doKey === 'leave_alone') return 'Leave alone';
  if (doKey === 'file') return 'Create task';
  return 'Wake owner';
}

function editHref(m: PlaceMonitor, t: TaskData): string | null {
  if (m.on_kind === 'floor' || m.builtin) return null;
  if (m.on_kind === 'stage' && (m.pipeline_id || t.pipeline_id)) {
    const pid = m.pipeline_id ?? t.pipeline_id ?? '';
    const sid = m.stages?.[0] ?? t.stage_id ?? '';
    return `/tasks/${encodeURIComponent(pid)}?panel=${encodeURIComponent(sid ? `stage:${sid}` : 'pipeline')}`;
  }
  if (m.on_kind === 'pipeline' && (m.pipeline_id || t.pipeline_id)) {
    return `/tasks/${encodeURIComponent(m.pipeline_id ?? t.pipeline_id ?? '')}?panel=pipeline`;
  }
  if (m.on_kind === 'company') {
    if (m.id.startsWith('org:')) {
      return `/company/rules?panel=${encodeURIComponent(m.id)}`;
    }
    return '/company/rules?scope=pipelines';
  }
  if (m.on_kind === 'task') {
    return `/company/rules?panel=${encodeURIComponent(`stage:${m.id}`)}`;
  }
  return null;
}

/** Read-only SidePanel for Task `⋯ → Rules on this task`: lists every rule applying to this task narrowest-first, with "Edit where it lives" links. */
export function TaskRulesPanel({ t, onClose }: { t: TaskData; onClose: () => void }) {
  const on = `task:${t.id}`;
  const q = useQuery({ ...placeMonitorsQuery(on), retry: false });

  const groups = q.data?.groups ?? [];
  const total = groups.reduce((acc, g) => acc + g.monitors.length, 0);
  const title = t.number ? `Rules on #${t.number}` : 'Rules on this task';

  return (
    <div
      className="tr-overlay"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <SidePanel className="tr-panel" title={title} count={total || undefined} target={`task-rules:${t.id}`} onClose={onClose}>
        <section className="rail-sec">
          <p className="tr-muted">Read only. Edit each rule where it lives.</p>
          {q.isPending ? (
            <p className="tr-muted">Loading rules…</p>
          ) : q.isError ? (
            <p className="tr-muted">{"Couldn't load rules for this task."}</p>
          ) : groups.length === 0 ? (
            <Empty title="No rules on this task" />
          ) : (
            <div className="tr-groups">
              {groups.map((g) => (
                <div key={g.level} className="tr-group">
                  <h4 className="tr-group-head">{LEVEL_LABELS[g.level] ?? g.level}</h4>
                  {g.monitors.map((m) => {
                    const href = editHref(m, t);
                    const ask = m.ask?.trim() ?? '';
                    return (
                      <div key={m.id} className="tr-row" data-target={`monitor:${m.id}`}>
                        <Icon name="rules" />
                        <div className="tr-row-main">
                          <span className="tr-row-top">{`${whenWords(m)} → ${doWords(m)}`}</span>
                          <span className={ask ? 'tr-row-if' : 'tr-row-if is-free'}>{ask || 'Always runs'}</span>
                          <div className="tr-row-foot">
                            <span className="tr-row-cost">{m.cost === 'free' ? 'Free' : 'Decision model'}</span>
                            {href ? (
                              <Link className="tr-edit-link" href={href} onClick={onClose}>
                                Edit where it lives
                              </Link>
                            ) : (
                              m.builtin && <span className="tr-row-cost">Built in</span>
                            )}
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              ))}
            </div>
          )}
        </section>
      </SidePanel>
    </div>
  );
}
