import { useEffect, useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { CenteredCard } from '@/pagekinds';
import type { StartScreenKind } from './queries';
import './start.css';

/* Before the app can open: sign in, a refusal, signed out, and the two boot failures. The server's own pages do the
   signing in (/auth/...); these only point at them. They draw without the action layer, which is not up yet. */

const LOGOUT = '/api/v2/logout';
// The mock's down card tries again by itself after this long.
const AGAIN_S = 8;

// Tico support is a chat inside the app (ui/support.ts); with no app open there is nowhere to link, so the foot only names it.
const Support = () => <>Contact Tico support</>;

/* Where a sign-in comes back to: the path, and only the search words that pick a page's tab, view or open item, as
   plain ids. Never the fragment, and never anything else in the search (a one-time code, a token): those would ride
   to the sign-in server in its address. */
const BACK_KEYS = [
  'tab', 'view', 'panel', 'open', 'chat', 'setup', 'kind', 'date', 'box', 'who', 'lane', 'section', 'scope', 'focus',
  // the one item a page's own address opens: a file (and its version), a message, a goal, a risk, a watch's match
  'tool', 'skill', 'proposal', 'file', 'v', 'vs', 'revision', 'm', 'goal', 'risk', 'watch', 'match', 'id',
];
const PLAIN = /^"?[\w:.-]{1,100}"?$/;

/** The address to come back to after signing in (see BACK_KEYS). */
export function backAddress(path = location.pathname, search = location.search): string {
  const from = new URLSearchParams(search);
  const keep = new URLSearchParams();
  for (const k of BACK_KEYS) {
    const v = from.get(k);
    if (v && PLAIN.test(v)) keep.set(k, v);
  }
  const s = keep.toString();
  return s ? `${path}?${s}` : path;
}

/** The server's sign-in path, coming back here after. */
export function signInHref(path: string, back = backAddress()): string {
  return `${path}${path.includes('?') ? '&' : '?'}next=${encodeURIComponent(back)}`;
}

export interface StartScreenProps {
  screen: StartScreenKind;
  error: unknown;
  retry: () => void;
  busy?: boolean;
}

export function StartScreen({ screen, error, retry, busy = false }: StartScreenProps) {
  const api = error instanceof ApiError ? error : null;
  if (screen === 'signin') {
    const signIn = api?.signIn ?? '/auth/sign-in';
    const oidc = signIn.startsWith('/auth/');
    return (
      <CenteredCard
        title="Sign in to Tico"
        path="/signin"
        actions={
          <>
            <a className="btn btn-fill" href={signInHref(signIn)}>
              Sign in
            </a>
            {oidc ? (
              <a className="btn" href={signInHref('/auth/login?prompt=select_account')}>
                Use another account
              </a>
            ) : null}
          </>
        }
        foot={<Support />}
      />
    );
  }
  if (screen === 'signed-out')
    return (
      <CenteredCard
        title="You're signed out"
        path="/signed-out"
        actions={
          <Button variant="primary" onClick={() => location.reload()}>
            Sign in
          </Button>
        }
        foot={<Support />}
      />
    );
  if (screen === 'refused')
    return (
      <CenteredCard
        title="You're not on the list"
        path="/refused"
        fault="alert"
        text={api?.message}
        actions={
          <a className="btn btn-fill" href={LOGOUT}>
            Use another account
          </a>
        }
        foot={<Support />}
      />
    );
  if (screen === 'timed-out')
    return (
      <CenteredCard
        title="Couldn't load Tico"
        path="/timed-out"
        fault="alert"
        text="Tico took too long to answer."
        actions={
          <Button variant="primary" busy={busy} onClick={retry}>
            Try again
          </Button>
        }
        foot={<Support />}
      />
    );
  return <Down retry={retry} busy={busy} />;
}

/** The server did not answer: it tries again by itself, and says when. */
function Down({ retry, busy }: { retry: () => void; busy: boolean }) {
  const [left, setLeft] = useState(AGAIN_S);
  useEffect(() => {
    if (busy) return;
    const t = setTimeout(() => {
      if (left > 1) return setLeft(left - 1);
      setLeft(AGAIN_S);
      retry();
    }, 1000);
    return () => clearTimeout(t);
  }, [left, busy, retry]);
  return (
    <CenteredCard
      title="Can't reach Tico"
      path="/down"
      fault="offline"
      text={busy ? 'Trying again.' : `The server did not answer. Trying again in ${left} seconds.`}
      body={
        <ul className="q-try">
          <li>Check your internet connection.</li>
          <li>If your company runs its own server, check that it is running.</li>
          <li>Still stuck? Write to Tico support.</li>
        </ul>
      }
      actions={
        <Button variant="primary" busy={busy} onClick={retry}>
          Try again
        </Button>
      }
      foot={<Support />}
    />
  );
}
