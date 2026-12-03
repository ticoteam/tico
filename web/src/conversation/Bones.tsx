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
