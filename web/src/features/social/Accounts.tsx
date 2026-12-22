import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import type { SocialAccount } from '@/api/schema';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Pill } from '@/kit/Pill';
import { Row } from '@/kit/Row';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { Section } from '@/pagekinds';
import { Confirm, OutsideLink, ReadBody } from './parts';
import { accountsQuery, connectAccount, disconnectAccount, followSignIn, policyQuery, refreshAccounts, savePolicy } from './queries';
import { accountName, errorMessage, handle, httpsUrl, platformName, PLATFORMS } from './values';

export function Accounts({ admin }: { admin: boolean }) {
  const read = useQuery(accountsQuery);
  const client = useQueryClient();
  const [target, setTarget] = useState<SocialAccount | null>(null);
  // the platforms' picture links expire: one that does not load gives way to the initials
  const [lost, setLost] = useState<Record<string, string>>({});
  const disconnect = useMutation({
    mutationFn: disconnectAccount,
    onSuccess: () => {
      setTarget(null);
      refreshAccounts(client);
      toast({ text: 'Account disconnected' });
    },
  });
  const connect = useMutation({
    mutationFn: async (platform: string) => followSignIn((await connectAccount(platform)).auth_url),
    onError: (error) => toast({ text: errorMessage(error), kind: 'failed' }),
  });
  const accounts = read.data?.accounts ?? [];
  return <>
    <Section name="Connected accounts" count={read.data && accounts.length}>
      <ReadBody read={read} name="connected accounts">
        {accounts.length ? accounts.map((account) => {
          const name = accountName(account);
          const photo = httpsUrl(account.profile_picture);
          const state = account.needs_reconnection ? 'Needs reconnection' : account.is_active ? 'Active' : 'Inactive';
          return <Row key={account.account_id} className="social-row social-account" title={name}>
            {photo && photo !== lost[account.account_id]
              ? <img className="social-avatar" src={photo} alt="" referrerPolicy="no-referrer" onError={() => setLost((was) => ({ ...was, [account.account_id]: photo }))} />
              : <Avatar kind="person" name={name} size={28} decorative />}
            <div className="social-grow">
              <strong>{name}</strong>
              <div className="social-meta">
                <span>{platformName(account.platform)}</span>
                {account.username && <OutsideLink url={account.profile_url}>{handle(account.username)}</OutsideLink>}
              </div>
            </div>
            <Pill flag={account.needs_reconnection}>{state}</Pill>
            {admin && <Button variant="quiet" aria-label={`Disconnect ${name}`} onClick={() => { disconnect.reset(); setTarget(account); }}>Disconnect</Button>}
          </Row>;
        }) : <Empty title="No social accounts connected" />}
      </ReadBody>
    </Section>
    {admin && <Section name="Connect an account">
      <div className="social-platforms">
        {PLATFORMS.map(({ value, label }) => (
          <Button key={value} icon="plus" busy={connect.isPending && connect.variables === value} disabled={connect.isPending && connect.variables !== value}
            aria-label={`Connect ${label}`} onClick={() => connect.mutate(value)}>
            {label}
          </Button>
        ))}
      </div>
    </Section>}
    <Confirm
      open={target !== null} title={target ? `Disconnect ${accountName(target)}?` : 'Disconnect account?'}
      description="This account will no longer be available for posting or replies."
      label="Disconnect" busy={disconnect.isPending} error={disconnect.error}
      onClose={() => setTarget(null)} onConfirm={() => { if (target) disconnect.mutate(target.account_id); }}
    />
  </>;
}

const CHOICES = [
  { value: 'on_their_own', label: 'On their own' },
  { value: 'ask_first', label: 'Ask first' },
  { value: 'never', label: 'Never' },
] as const;

export function PostingPolicy({ admin }: { admin: boolean }) {
  const read = useQuery(policyQuery);
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: savePolicy,
    onSuccess: (policy) => {
      client.setQueryData(policyQuery.queryKey, policy);
      toast({ text: 'Posting policy saved' });
    },
    onError: (error) => toast({ text: errorMessage(error), kind: 'failed' }),
  });
  const choice = read.data?.effective['social:external'] ?? read.data?.settings['social:external'] ?? 'ask_first';
  return <Section name="Posting policy">
    <ReadBody read={read} name="posting policy">
      <Row className="social-row" title="Agents sending posts and replies">
        <span className="row-title social-grow">Agents sending posts and replies</span>
        {admin
          ? <Select label="Social posting policy" labelHidden look="quiet" options={CHOICES} value={choice} disabled={save.isPending}
              onValueChange={(next) => { if (next !== choice) save.mutate(next); }} />
          : <Pill>{CHOICES.find(({ value }) => value === choice)?.label ?? 'Ask first'}</Pill>}
      </Row>
    </ReadBody>
  </Section>;
}
