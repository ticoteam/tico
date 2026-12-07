import type { ReactNode } from 'react';
import './threads.css';

export function ThreadPane({ children }: { children: ReactNode }) {
  return (
    <main className="pane page page-thread pk pk-split is-open" aria-label="Thread">
      <section className="conv" aria-label="Thread">{children}</section>
    </main>
  );
}
