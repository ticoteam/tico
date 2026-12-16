import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Pill } from '@/kit/Pill';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { errorText } from './errors';
import { permissionsKeys, permissionsRulesQuery, savePermissionRule } from './queries';
import { roleWords } from './words';
import './permissions.css';

const RULE_LABELS: readonly { key: string; label: string; detail: string }[] = [
  { key: 'agent_ops_manages_bots', label: 'Agent Ops manages agents', detail: 'Allow Agent Ops runs to manage non-built-in agents' },
  { key: 'managers_manage_reports', label: 'Managers manage reports', detail: 'Allow manager agents to update their direct reports' },
  { key: 'members_add_bots_and_keys', label: 'Members add agents and keys', detail: 'Allow members to add agents and store keys for agents they manage' },
  {
    key: 'personal_token_approvals',
    label: 'Personal API approvals',
    detail: 'Allow people to use their own API credentials to approve outbound actions and give OKs',
  },
  { key: 'support_access', label: 'Tico support access', detail: 'Allow owners or admins to grant time-limited support sessions' },
  { key: 'delegated_bots_direct', label: 'Direct delegated writes', detail: 'Allow Tico, Agent Ops and the Tools Owner to make safe changes without confirmation cards' },
  { key: 'org_rule_checks', label: 'Org rule checks', detail: 'Check outputs against company rules' },
  { key: 'topic_fresh', label: 'Fresh topic chats', detail: 'Start direct chats fresh when the topic changes' },
];

/** The company's access defaults and rule switches: who may manage agents, add keys, approve with their own token, and
    the checks every output gets. Drawn in Rules › Defaults, beside the rules it sets the ground for. */
export function CompanyDefaults() {
  const qc = useQueryClient();
  const q = useQuery(permissionsRulesQuery);
  const [busy, setBusy] = useState<string | null>(null);

  const toggle = async (key: string, next: boolean) => {
    setBusy(key);
    try {
      await savePermissionRule(key, next);
      await qc.invalidateQueries({ queryKey: permissionsKeys.rules() });
      toast({ text: 'Rule updated', kind: 'done' });
    } catch (err) {
      toast({ text: errorText(err, "Couldn't update rule") });
    } finally {
      setBusy(null);
    }
  };

  if (q.isPending) return <p className="perm-note">Loading company defaults...</p>;
  if (q.isError) {
    return (
      <div role="alert" className="perm-result">
        <p className="perm-note">{errorText(q.error, "Couldn't load company defaults")}</p>
        <Button variant="quiet" onClick={() => void q.refetch()}>
          Retry
        </Button>
      </div>
    );
  }
  if (!q.data) return <Empty title="Company defaults unavailable" />;

  const adminSet = new Set(q.data.admin_rules);

  return (
    <div className="perm-panel">
      <div className="perm-block">
        <h3 className="perm-block-head">Defaults</h3>
        <div className="perm-kv">
          <span>Your role</span>
          <Pill>{roleWords(q.data.you)}</Pill>
        </div>
        <div className="perm-kv">
          <span>Agent limit per member</span>
          <Pill>{String(q.data.member_bot_limit)}</Pill>
        </div>
        <div className="perm-kv">
          <span>Sign-in allowlist and roles</span>
          <Link className="perm-link" to="/settings/$section" params={{ section: 'people' }}>
            Open settings
          </Link>
        </div>
      </div>

      <div className="perm-block">
        <h3 className="perm-block-head">Company rules</h3>
        {RULE_LABELS.filter((r) => typeof q.data.rules[r.key] === 'boolean').map((item) => {
          const canEdit = q.data.can_edit_all || (q.data.can_edit_admin_rules && adminSet.has(item.key));
          return (
            <div key={item.key} className="perm-kv">
              <div className="perm-row-main">
                <span className="perm-row-name">{item.label}</span>
                <span className="perm-row-sub is-wrap">{item.detail}</span>
              </div>
              <Switch
                label={item.label}
                labelHidden
                checked={Boolean(q.data.rules[item.key])}
                disabled={!canEdit || busy === item.key}
                onCheckedChange={(next) => void toggle(item.key, next)}
              />
            </div>
          );
        })}
      </div>
    </div>
  );
}
