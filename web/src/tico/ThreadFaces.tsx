import { useNavigate } from '@tanstack/react-router';
import { useActor } from '@/data';
import { Avatar } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { chatAddress } from '@/lib';
import { byUrgency, type Ping } from '@/shell';
import { usePhoneCards } from '@/shell/phone';
import { useThreadPings } from './TicoDock';

/* The phone's faces under the thread's title (tico-chat-first-t1.html, "Tap a face"): the teammates the thread pings
   (useThreadPings), each with its mark: a spinner while their task is
   open, amber when one waits on you, a check when all are done. Who waits on you comes first (byUrgency). A face opens your one chat with them (`?chat=`), which
   lies over Tico's card as a sheet (shell/phone). */
export function ThreadFaces() {
  const pings = useThreadPings();
  if (!pings.size) return null;
  return (
    <div className="th-faces" aria-label="Who this thread pings">
      {byUrgency(pings).map(([id, ping]) => (
        <Face key={id} id={id} ping={ping} />
      ))}
    </div>
  );
}

function Face({ id, ping }: { id: string; ping: Ping }) {
  const navigate = useNavigate();
  const phone = usePhoneCards();
  const who = useActor(id);
  if (!who) return null;
  const open = () => {
    phone?.overTico();
    void navigate({ to: '.', search: (prev: Record<string, unknown>) => ({ ...prev, chat: chatAddress(who.id, who.kind) }) } as never);
  };
  return (
    <button type="button" className="th-face" aria-label={who.name} title={who.name} onClick={open}>
      <Avatar decorative kind={who.kind} name={who.name} hue={who.hue ?? 0} size={22} />
      {ping === 'ask' ? (
        <FlowMark size={10} className="desk-ping" label="Waits on you" />
      ) : ping === 'work' ? (
        <span className="desk-ping desk-spin" aria-hidden="true" />
      ) : (
        <span className="desk-ping desk-done" aria-hidden="true">
          <Icon name="check" />
        </span>
      )}
    </button>
  );
}
