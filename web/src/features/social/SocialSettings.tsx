import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useEffect, useState } from 'react';
import { meQuery } from '@/data';
import { accessQuery } from '@/features/settings/routing';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { Row } from '@/kit/Row';
import { Segmented } from '@/kit/Segmented';
import { useHeld } from '@/kit/Skeleton';
import { SkRows } from '@/pagekinds';
import { Accounts, PostingPolicy } from './Accounts';
import { Analytics } from './Analytics';
import { Inbox } from './Inbox';
import { ReadBody } from './parts';
import { Posts } from './Posts';
import { accountsQuery, policyQuery, postsQuery, refreshAccounts, statusQuery } from './queries';
import { handle, platformName } from './values';
import './social.css';

const TABS = [
  { value: 'posts', label: 'Posts & Queue' },
  { value: 'inbox', label: 'Inbox & Reviews' },
  { value: 'analytics', label: 'Analytics & Schedule' },
] as const;
type Tab = typeof TABS[number]['value'];
const CALLBACK = [
  'connected', 'error', 'platform', 'username', 'profileId', 'accountId', 'request_id', 'stage',
  'missing_permissions', 'accountNotice', 'billingNotice', 'connect_token',
] as const;

function callback(search: string) {
  const params = new URLSearchParams(search);
  const error = params.get('error');
  const connected = params.get('connected');
  if (error) {
    const platform = params.get('platform');
    return { error: true, message: `${platform ? platformName(platform) : 'Account'} connection failed: ${error}` };
  }
  if (connected) {
    const username = params.get('username');
    return { error: false, message: `${platformName(connected)} connected${username ? ` · ${handle(username)}` : ''}` };
  }
  return null;
}

export function SocialSettings() {
  const router = useRouter();
  const client = useQueryClient();
  const [notice] = useState(() => callback(router.history.location.search));
  useEffect(() => {
    if (!notice) return;
    const { pathname, search, hash } = router.history.location;
    if (!callback(search)) return;
    const rest = new URLSearchParams(search);
    CALLBACK.forEach((key) => rest.delete(key));
    const suffix = rest.size ? `?${rest.toString()}` : '';
    router.history.replace(`${pathname}${suffix}${hash}`);
    refreshAccounts(client);
  }, [client, router, notice]);
  const [tab, setTab] = useState<Tab>('posts');
  const status = useQuery(statusQuery);
  const me = useQuery(meQuery).data;
  const on = status.data?.gateway_connected === true && status.data.configured;
  const access = useQuery({ ...accessQuery, enabled: me?.role === 'person' && on, retry: false });
  // The page's sections stand one over the other: drawn as each is read, one would push the next down.
  const accounts = useQuery({ ...accountsQuery, enabled: on });
  const policy = useQuery({ ...policyQuery, enabled: on });
  const posts = useInfiniteQuery({ ...postsQuery, enabled: on });
  const held = useHeld(status.isPending || (on && ([accounts, policy, posts].some((r) => r.isPending) || access.isLoading)), 2500);
  const canSend = me?.role === 'owner' || me?.role === 'person';
  const admin = me?.role === 'owner' || (canSend && access.data?.you === 'admin');

  return <div className="social">
    {notice && <div className="social-notice" role={notice.error ? 'alert' : 'status'}>{notice.message}</div>}
    {held ? <SkRows rows={6} /> : <ReadBody read={status} name="Social status">
      {!status.data?.gateway_connected ? <Empty title="Connect the Tico Gateway to use Social" icon="link">
        <Link className="btn" href="/settings/providers">Open Providers</Link>
      </Empty> : !status.data.configured ? <Empty title="Social is not enabled on Tico Gateway yet" icon="link" /> : <>
        <Row className="social-row" title="Tico Gateway">
          <span className="row-title social-grow">{status.data.profile?.name ?? 'Tico Gateway'}</span>
          <Pill>Gateway connected</Pill>
        </Row>
        <Accounts admin={admin} />
        <PostingPolicy admin={admin} />
        <div className="social-tabs"><Segmented label="Social view" options={TABS} value={tab} onValueChange={setTab} /></div>
        {tab === 'posts' && <Posts admin={admin} actor={me?.id} />}
        {tab === 'inbox' && <Inbox canSend={canSend} />}
        {tab === 'analytics' && <Analytics admin={admin} />}
      </>}
    </ReadBody>}
  </div>;
}
