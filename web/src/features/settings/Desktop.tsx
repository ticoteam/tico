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

export function TicoSection({ version, update, owner = false }: { version?: string; update?: ReleaseOffer; owner?: boolean }) {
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
  const [refused, setRefused] = useState('');
  const onCall = isCallActive(call) || away.open;

  // The bridge has no change event: read again whenever this tab comes back on screen.
  useEffect(() => {
    if (!visible) return;
    let on = true;
    desktopApp()
      ?.updateState()
      .then((s) => on && setUpdate(s), () => undefined);
    return () => {
      on = false;
    };
  }, [visible]);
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
          {refused && (
            <span className="set-cmd-note" role="status">
              {refused}
            </span>
          )}
        </Line>
        {login !== null && <SwitchLine label="Open at login" target="setting:open-at-login" checked={login} onChange={(on) => void setOpenAtLogin(on)} />}
    </>
  );
}
