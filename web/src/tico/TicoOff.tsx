import { useState } from 'react';
import { run } from '@/actions';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { usePhoneCards } from '@/shell/phone';

/* An invited teammate may arrive here before the owner connects AI. Their shared work is already available. */
export function TicoOff({ canTurnOn, skippedAI }: { canTurnOn: boolean; skippedAI: boolean }) {
  const phone = usePhoneCards();
  const offerProviders = canTurnOn && skippedAI;
  const title = offerProviders ? 'Your workspace is ready' : 'The Assistant is off';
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
      <Empty icon="asleep" title={title} text={canTurnOn ? note || hint : 'You can still work on tasks. Ask the owner to turn on the Assistant.'}>
        {offerProviders && <Link className="btn btn-fill" href="/settings/providers">Connect your AI</Link>}
        {canTurnOn ? (
          <Button variant={offerProviders ? 'plain' : 'primary'} busy={pending} disabled={pending} onClick={() => press()}>
            {offerProviders ? 'Turn on Assistant' : 'Turn on'}
          </Button>
        ) : (
          <Link className="btn btn-fill" href="/tasks" onClick={() => phone?.tuck()}>Open Tasks</Link>
        )}
      </Empty>
    </div>
  );
}
