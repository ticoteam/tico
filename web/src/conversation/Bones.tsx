import { Skeleton, useDelayed } from '@/kit/Skeleton';

// Fixed, uneven lines per message (threads.js skConv), so the bones never read as a pattern.
const LINES = [[62, 88, 40], [78, 54], [90, 70, 82, 36], [48], [84, 66]];

/** A chat's bones while its messages load, after 150 ms: a face and a name on one line, then a few lines a message. */
export function MessageBones({ label = 'Loading messages', className = 'chat-body' }: { label?: string; className?: string }) {
  const shown = useDelayed(150);
  if (!shown) return <div className={className} aria-hidden="true" />;
  return (
    <div className={className} role="status" aria-busy="true" aria-label={label}>
      {LINES.map((lines, i) => (
        <div key={i} className="msg is-skeleton" aria-hidden="true">
          <div className="msg-main">
            <div className="msg-meta">
              <Skeleton className="sk-av sk-16" />
              <Skeleton width={24} />
            </div>
            {lines.map((w, j) => (
              <Skeleton key={j} width={w} />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

/** A whole chat on its way: its bones, over the room its message box will take, so nothing moves as the chat lands.
    `page`: in a page's own chat (Conversation's `page` variant), with that chat's margins. */
export function ChatBones({ page = false, label }: { page?: boolean; label?: string }) {
  const chat = (
    <>
      <MessageBones label={label} />
      <div className="chat-foot" data-posting aria-hidden="true" />
    </>
  );
  return page ? <div className="tv-col chat-page">{chat}</div> : chat;
}
