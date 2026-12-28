import { useEffect, useState } from 'react';
import { refusal, run } from '@/actions';
import type { ReleaseOffer } from '@/data';
import { desktop, desktopApp, useCallWindow, type UpdateState } from '@/desktop';
import { isCallActive, useCall } from '@/features/calls/routing';
import { Facts, LabelValue } from '@/kit/LabelValue';
import { toast } from '@/kit/Toast';
import { Section } from '@/pagekinds';
import { Line, SwitchLine, Verb, useVisible } from './parts';
import { Version } from './Version';

/* General › Tico (t-settings-general): the version this company runs. Inside the desktop app (a browser has no bridge)
   also its update (restarting is refused while a call is on) and whether it opens at login: this computer's own. The
   iPhone app updates through the App Store and has neither, so it shows only its version. */

const AFTER_CALL = 'Restart after the call ends';
const vPrefix = (v: string) => (/^\d/.test(v) ? `v${v}` : v);

export function TicoSection({ version, update, owner = false }: { version?: string; update?: ReleaseOffer; owner?: boolean | null }) {
  return (
    <Section name="Tico" target="setting:tico">
      <Facts label="Tico">
        {update ? <Version update={update} owner={owner} desktop={!!desktopApp()} /> : <LabelValue label="Version">{version}</LabelValue>}
        {desktopApp() ? <Desktop /> : <AppVersion />}
      </Facts>
    </Section>
  );
}

/** The iPhone app has no updater or login item to show: only which build this is. */
function AppVersion() {
  const version = desktop()?.version;
  return version ? <LabelValue label="App">{vPrefix(version)}</LabelValue> : null;
}

function Desktop() {
  const visible = useVisible();
  const call = useCall();
  const away = useCallWindow();
  const [update, setUpdate] = useState<UpdateState | null>(null);
  const [login, setLogin] = useState<boolean | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkedNote, setCheckedNote] = useState('');
  const [refused, setRefused] = useState('');
  const onCall = isCallActive(call) || away.open;

  // Read update state when this tab becomes visible and subscribe to live push events when the shell provides them.
  useEffect(() => {
    if (!visible) return;
    let on = true;
    const app = desktopApp();
    void app?.updateState().then((s) => on && setUpdate(s), () => undefined);
    const off = app?.onUpdateState?.((s) => on && setUpdate(s));
    return () => {
      on = false;
      off?.();
    };
  }, [visible]);

  // Fallback polling while downloading for older shells that lack onUpdateState.
  useEffect(() => {
    if (!visible || update?.state !== 'downloading') return;
    const app = desktopApp();
    if (!app || app.onUpdateState) return;
    let on = true;
    const timer = setInterval(() => void app.updateState().then((s) => on && setUpdate(s), () => undefined), 2000);
    return () => {
      on = false;
      clearInterval(timer);
    };
  }, [visible, update?.state]);
  useEffect(() => {
    let on = true;
    desktopApp()
      ?.openAtLogin()
      .then((v) => on && setLogin(v), () => undefined);
    return () => {
      on = false;
    };
  }, []);

  const restart = async () => {
    if (onCall) return setRefused(AFTER_CALL);
    const r = await run('settings.restartToUpdate', {}, { via: 'click' });
    if (!r.ok) setRefused(/call is live/i.test(r.error ?? '') ? AFTER_CALL : "Couldn't restart");
  };
  const checkNow = async () => {
    const app = desktopApp();
    if (!app || checking) return;
    setChecking(true);
    setCheckedNote('');
    try {
      await app.checkForUpdates();
      const next = await app.updateState();
      setUpdate(next);
      if (next.state === 'none') setCheckedNote('Up to date');
    } catch {
      setCheckedNote("Couldn't check");
    } finally {
      setChecking(false);
    }
  };
  const setOpenAtLogin = async (want: boolean) => {
    setLogin(want);
    const r = await run('settings.openAtLogin', { on: want }, { via: 'click' });
    if (r.ok && typeof r.out === 'boolean') return setLogin(r.out);
    if (!r.ok) {
      setLogin(!want);
      toast(refusal(r, "Couldn't save"));
    }
  };

  const appVersion = desktopApp()?.version ?? '';
  const STATE_WORD: Record<UpdateState['state'], string> = { none: 'up to date', downloading: 'downloading', ready: 'ready', error: 'update failed' };
  const stateText = update ? STATE_WORD[update.state] : '';
  const targetVersion = update?.state === 'ready' || update?.state === 'downloading' ? update.version : '';
  const display = [appVersion && vPrefix(appVersion), targetVersion ? `${vPrefix(targetVersion)} ${stateText}` : stateText].filter(Boolean).join(' · ');

  return (
    <>
        <Line label="Desktop app" target="setting:updates">
          {display}
          {update?.state === 'ready' && <Verb onClick={() => void restart()}>Restart to update</Verb>}
          {update && (update.state === 'none' || update.state === 'error') && !checking && (
            <Verb onClick={() => void checkNow()}>Check for updates</Verb>
          )}
          {(checking || refused || checkedNote) && (
            <span className="set-cmd-note" role="status">
              {checking ? 'Checking…' : refused || checkedNote}
            </span>
          )}
        </Line>
        {login !== null && <SwitchLine label="Open at login" target="setting:open-at-login" checked={login} onChange={(on) => void setOpenAtLogin(on)} />}
    </>
  );
}
