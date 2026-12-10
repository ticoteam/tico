import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useLocation, useNavigate, useRouter } from '@tanstack/react-router';
import { useMemo, useState } from 'react';
import { ApiError } from '@/api/client';
import type { PageShown } from '@/api/schema';
import { liveSrc, LIVE_SANDBOX } from '@/conversation';
import { APP_SANDBOX, configQuery, useAppBridge, type AppPage } from '@/data';
import { frameDoc, markChanges, parsePage, pageVersionQuery } from '@/features/task/routing';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover';
import { Document, ReadFault } from '@/pagekinds';
import { FileGet } from './FileViewer';
import { Face, validAt, when } from './parts';
import { PageActionDialog, type PageAction } from './PageActionDialog';
import {
  convertPage,
  fileUrl,
  fileVersionsQuery,
  libraryPageQuery,
  pageHref,
  refreshPages,
  requestPageAccess,
  sharePage,
  type FileVersion,
  type PagesSearch,
} from './queries';
import type { FilesSearch } from './search';
import './pages.css';

const sandbox = 'allow-popups allow-popups-to-escape-sandbox';
const markedSandbox = `allow-scripts ${sandbox}`;

export function LibraryPage({ id, search, basePath = '/library/pages' }: { id: string; search: PagesSearch | FilesSearch; basePath?: string }) {
  const router = useRouter();
  const openedFromThread = useLocation({ select: (location) => (location.search as Record<string, unknown>).via === 'thread' });
  const { data, error } = useSuspenseQuery(libraryPageQuery(id));
  const { page } = data;
  const config = useQuery(configQuery);
  const version = search.v ?? page.version;
  const current = version === page.version;
  const live = current && !page.archived ? liveSrc(page.src, config.data) : null;
  // An app runs sealed, with its bridge, only from its live address (the current version, served with a key).
  const app = live && page.app ? { page: id, version: page.version } : null;
  const history = useQuery(fileVersionsQuery(id));
  const versions = history.data ?? [];
  const before = versions.filter((v) => v.version < version);
  const against = before.some((v) => v.version === search.vs) ? search.vs : undefined;
  const text = useQuery({
    ...pageVersionQuery(id, version),
    enabled: !!version && (!live || !!against),
  });
  const prior = useQuery({ ...pageVersionQuery(id, against ?? 0), enabled: !!against });
  const [action, setAction] = useState<PageAction | null>(null);
  const [converting, setConverting] = useState(false);
  const [sharing, setSharing] = useState(false);
  const [requesting, setRequesting] = useState(false);
  const [requested, setRequested] = useState(false);
  const handleConvert = async () => {
    setConverting(true);
    try {
      await convertPage(id);
      await refreshPages(id);
    } finally {
      setConverting(false);
    }
  };
  const handleShare = async () => {
    const target = data.share_offer?.target;
    if (!target) return;
    setSharing(true);
    try {
      await sharePage(id, target);
      await refreshPages(id);
    } finally {
      setSharing(false);
    }
  };
  const handleRequestAccess = async () => {
    setRequesting(true);
    try {
      await requestPageAccess(id, data.share_offer?.target ? { target: data.share_offer.target } : {});
      setRequested(true);
    } finally {
      setRequesting(false);
    }
  };
  const replace = (change: PagesSearch) => void router.navigate({ href: pageHref({ ...search, ...change }, basePath), replace: openedFromThread });
  const leave = () => router.navigate({ href: pageHref({ ...search, file: undefined, v: undefined, vs: undefined }, basePath), replace: true });
  const navigateTo = (file: string) => router.navigate({ href: pageHref({ file }, basePath) });
  const latest = versions.find((v) => v.version === version);
  const writtenAt = validAt(latest?.created_at) ?? validAt(page.updated_at);
  // A phone's head has room for the version, Download and the menu only: Latest and Close changes go in the menu.
  const cards = useCards();
  const toLatest = current ? undefined : () => replace({ v: undefined, vs: undefined });
  const closeChanges = against ? () => replace({ vs: undefined }) : undefined;
  const { html, marked, noChanges } = useMemo(() => {
    if (text.data === undefined || (against && prior.data === undefined)) return {};
    const doc = parsePage(text.data);
    const count = against && prior.data !== undefined ? markChanges(parsePage(prior.data), doc) : undefined;
    const isMarked = count !== undefined;
    return { html: frameDoc(doc, isMarked, isMarked), marked: isMarked, noChanges: count === 0 };
  }, [against, prior.data, text.data]);
  // Refused rereads can retain cached data in the suspense query.
  if (error instanceof ApiError && [401, 403, 404].includes(error.status)) throw error;

  return (
    <>
      <Document
        title={page.title}
        path={pageHref({ file: id }, basePath)}
        className="lib lib-page"
        sub={
          <span className="page-meta">
            {writtenAt && <Ago at={writtenAt} />}
            {page.audience_mode === 'inherit' && (
              <>
                <Pill>Same as {page.audience_container?.label ?? 'container'}</Pill>
                {data.can_convert && (
                  <Button variant="quiet" disabled={converting} busy={converting} onClick={handleConvert}>
                    Convert
                  </Button>
                )}
              </>
            )}
            {page.audience_mode === 'listed' && <Pill>Listed</Pill>}
            {page.audience_mode === 'everyone' && <Pill>Everyone</Pill>}
            {data.share_offer?.can_share && (
              <Button variant="quiet" disabled={sharing} busy={sharing} onClick={handleShare}>
                Share ({data.share_offer.missing_count})
              </Button>
            )}
            {!data.share_offer?.can_share && (data.can_request_access || data.share_offer?.can_request_access) && (
              <Button variant="quiet" disabled={requesting || requested} busy={requesting} onClick={handleRequestAccess}>
                {requested ? 'Access requested' : 'Request access'}
              </Button>
            )}
            {page.archived && <Pill>Archived</Pill>}
          </span>
        }
        after={<VersionPick id={id} versions={versions} version={version} onVersion={(v) => replace({ v: v === page.version ? undefined : v, vs: undefined })} />}
        onBack={openedFromThread ? undefined : () => void leave()}
        actions={
          <>
            {!cards && toLatest && <Button onClick={toLatest}>Latest</Button>}
            {!cards && closeChanges && <Button onClick={closeChanges}>Close changes</Button>}
            <FileGet url={fileUrl(id, version)} link="" />
          </>
        }
        more={
          <PageMenu
            id={id}
            data={data}
            compare={before.map((v) => v.version)}
            retryHistory={history.isError ? () => void history.refetch() : undefined}
            onOpen={setAction}
            onCompare={(v) => replace({ vs: v })}
            onLatest={cards ? toLatest : undefined}
            onCloseChanges={cards ? closeChanges : undefined}
          />
        }
        framed
        body={
          <div className="page-body-frame">
            {noChanges && <p className="page-no-change">No text changes</p>}
            <div className="frame is-inset">
              {live && !against ? (
                <HostedPage key={`${id}@${version}`} src={live} title={page.title} app={app} />
              ) : text.isError || prior.isError ? (
                <ReadFault what="This version" reads={[text, prior]} />
              ) : html ? (
                <iframe key={`${version}:${against ?? ''}`} srcDoc={html} sandbox={marked ? markedSandbox : sandbox} referrerPolicy="no-referrer" title={page.title} />
              ) : (
                <Empty title="Loading page…" />
              )}
            </div>
          </div>
        }
      />
      {action && <PageActionDialog key={action} action={action} data={data} onClose={() => setAction(null)} onLeave={leave} onDuplicate={navigateTo} />}
    </>
  );
}

function HostedPage({ src, title, app }: { src: string; title: string; app: AppPage | null }) {
  // Renewing a signed address during a reread keeps the same page running (and an app's bridge attached).
  const [initialSrc] = useState(src);
  const frame = useAppBridge(app);
  return <iframe ref={frame} src={initialSrc} sandbox={app ? APP_SANDBOX : LIVE_SANDBOX} referrerPolicy="no-referrer" title={title} />;
}

/** The version shown, and the others to switch to (DocPage's and FilesPage's `.ver-pick`); one version is just its number. */
function VersionPick({ id, versions, version, onVersion }: { id: string; versions: FileVersion[]; version: number; onVersion: (version: number) => void }) {
  if (versions.length < 2) return <span className="ver-pick">v{version}</span>;
  return (
    <Menu
      align="start"
      trigger={
        <button type="button" className="btn btn-quiet ver-pick" title="Versions" aria-label={`v${version}, versions`} data-target={`page-version:${id}`}>
          v{version}
          <Icon name="chevdown" />
        </button>
      }
    >
      {versions.map((v) => <MenuItem key={v.version} label={`v${v.version}`} meta={when(v.created_at)} lead={<Face actor={v.actor} />} on={v.version === version} onSelect={() => onVersion(v.version)} />)}
    </Menu>
  );
}

function PageMenu({
  id, data, compare, retryHistory, onOpen, onCompare, onLatest, onCloseChanges,
}: {
  id: string;
  data: PageShown;
  compare: number[];
  retryHistory?: () => void;
  onOpen: (action: PageAction) => void;
  onCompare: (version: number) => void;
  /** On a phone, in the menu instead of the head. */
  onLatest?: () => void;
  onCloseChanges?: () => void;
}) {
  const { page } = data;
  const navigate = useNavigate();
  return (
    <Menu trigger={<IconButton icon="more" label="Page actions" />}>
      {onLatest && <MenuItem label="Latest" onSelect={onLatest} />}
      {onCloseChanges && <MenuItem label="Close changes" onSelect={onCloseChanges} />}
      {(onLatest || onCloseChanges) && <MenuRule />}
      {data.can_manage && <MenuItem label="Who can see it" onSelect={() => onOpen('access')} />}
      <MenuItem label="Manage in Access & Budgets" icon="lock" onSelect={() => void navigate({ to: '/permissions', search: { tab: 'access', kind: 'page', id } })} />
      {retryHistory && <MenuItem label="Reload version history" icon="refresh" onSelect={retryHistory} />}
      {compare.length === 1 && <MenuItem label="What’s changed" icon="refresh" onSelect={() => onCompare(compare[0]!)} />}
      {compare.length > 1 && (
        <MenuSub label="What’s changed" icon="refresh">
          {compare.map((v) => <MenuItem key={v} label={`Since v${v}`} onSelect={() => onCompare(v)} />)}
        </MenuSub>
      )}
      {!page.archived && <MenuItem label="Pin to a sidebar" onSelect={() => onOpen('pin')} />}
      {page.may_write && <MenuItem label="Duplicate" onSelect={() => onOpen('duplicate')} />}
      {(data.can_manage || page.may_write) && <MenuItem label={page.archived ? 'Restore' : 'Archive'} icon="archive" onSelect={() => onOpen('archive')} />}
      {data.can_delete && (
        <>
          <MenuRule />
          <MenuItem label="Delete page" onSelect={() => onOpen('delete')} />
        </>
      )}
    </Menu>
  );
}
