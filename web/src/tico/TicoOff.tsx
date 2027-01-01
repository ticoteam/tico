import { useState } from 'react';
import { run } from '@/actions';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';

/* Tico is off (the old app's "The Assistant is off"): one Turn on for whoever the server lets turn it on, the plain
   state for everyone else. */
export function TicoOff({ canTurnOn, skippedAI }: { canTurnOn: boolean; skippedAI: boolean }) {
  const offerProviders = canTurnOn && skippedAI;
  const hint = offerProviders ? 'The Assistant is off. Connect your AI to run agents.' : undefined;
  const [pending, setPending] = useState(false);
  const [note, setNote] = useState('');
  const press = async () => {
    setPending(true);
    setNote('');
    const r = await run('tico.turnOn', {}, { via: 'click' });
    setPending(false);
    if (!r.ok) setNote('Could not turn it on. Try again.');
    else if (r.out !== 'active') setNote('Tico needs a computer before it can answer.');
  };
  return (
    <div className="chat-body">
      <Empty icon="asleep" title={offerProviders ? 'Your workspace is ready' : 'Tico is off'} text={canTurnOn ? note || hint : 'Ask the owner to turn it on.'}>
        {offerProviders && <Link className="btn btn-fill" href="/settings/providers">Connect your AI</Link>}
        {canTurnOn ? (
          <Button variant={offerProviders ? 'plain' : 'primary'} busy={pending} disabled={pending} onClick={() => press()}>
            {offerProviders ? 'Turn on Assistant' : 'Turn on'}
          </Button>
        ) : null}
      </Empty>
    </div>
  );
}
