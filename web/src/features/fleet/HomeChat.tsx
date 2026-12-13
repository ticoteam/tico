import { useState } from 'react';
import { AttachmentDrafts } from '@/conversation/Composer';
import { TeammateChat } from '@/features/team/exports';
import { IconButton } from '@/kit/IconButton';
import { Viewer } from '@/kit/Viewer';
import { stuckToBottom, watchKeyboard } from '@/lib';
import type { Person } from './model';

type Props = {
  person: Person;
  peers: Person[];
  select: (id: string) => void;
  close: () => void;
};

// Viewer mounts its portal after HomeChat. Attach when the actual sheet appears, including on slow first opens.
// On iOS the keyboard pans the visual viewport without resizing the page.
export function trackHomeKeyboard(body: HTMLElement | null) {
  const layer = body?.closest<HTMLElement>('.vw, dialog');
  if (!layer) return;
  let frame = 0;
  const stop = watchKeyboard(({ kb, top, up }) => {
    const pinned = stuckToBottom(layer);
    layer.style.setProperty('--mc-keys', (up ? kb : 0) + 'px');
    layer.style.setProperty('--mc-pan', (up ? top : 0) + 'px');
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => pinned.forEach((el) => (el.scrollTop = el.scrollHeight)));
  });
  return () => {
    stop();
    cancelAnimationFrame(frame);
  };
}

export function HomeChat({ person, peers, select, close }: Props) {
  const [attachments] = useState(() => new Map<string, File[]>());
  const index = peers.findIndex((p) => p.id === person.id);
  const previous = peers[index - 1];
  const next = peers[index + 1];

  return (
    <Viewer
      open
      className="mc-chat"
      title={person.name}
      onClose={close}
      actions={
        peers.length > 1 && (
          <>
            <IconButton
              icon="chevron"
              className="flip"
              label={previous ? 'Previous chat with ' + previous.name : 'Previous chat'}
              disabled={!previous}
              onClick={() => previous && select(previous.id)}
            />
            <IconButton icon="chevron" label={next ? 'Next chat with ' + next.name : 'Next chat'} disabled={!next} onClick={() => next && select(next.id)} />
          </>
        )
      }
    >
      <div ref={trackHomeKeyboard} className="mc-chat-body">
        <AttachmentDrafts value={attachments}>
          <TeammateChat key={person.id} who={person.id} />
        </AttachmentDrafts>
      </div>
    </Viewer>
  );
}
