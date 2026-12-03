import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type { PipelineLog } from '@/api/schema';
import { Ago } from '@/kit/Ago';
import { Dialog } from '@/kit/Dialog';
import { pipelineLogQuery, type Pipeline } from './queries';

type Line = PipelineLog['log'][number];

/** The board's Log (the page's ⋯ › Log): who did what and when, newest first. A save reads its first change whole, with
    its version; "and N more changes" opens the rest of that save's list (`changes`). */
export function BoardLog({ p, open, onOpenChange }: { p: Pipeline; open: boolean; onOpenChange: (open: boolean) => void }) {
  const log = useQuery({ ...pipelineLogQuery(p.id), enabled: open });
  const lines = log.data;
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Log" description={p.name} className="board-log">
      {log.isError ? (
        <p className="board-log-none">The Log could not be read. Try again in a moment.</p>
      ) : !lines ? (
        <p className="board-log-none">Reading the Log…</p>
      ) : lines.length === 0 ? (
        <p className="board-log-none">Nothing has changed on {p.name} yet</p>
      ) : (
        <ol className="board-log-lines">
          {lines.map((line, i) => (
            <LogLine key={`${line.at}:${i}`} line={line} />
          ))}
        </ol>
      )}
    </Dialog>
  );
}

function LogLine({ line }: { line: Line }) {
  const [whole, setWhole] = useState(false);
  const changes = line.changes ?? [];
  const more = changes.length - 1;
  // The server's line ends "and N more changes" after the first change: here that tail is the button that opens the rest.
  const tail = more > 0 ? ` and ${more} more change${more > 1 ? 's' : ''}` : '';
  const first = tail && line.text.endsWith(tail) ? line.text.slice(0, -tail.length) : line.text;
  return (
    <li className="board-log-line">
      <span>{first}</span>
      {tail && !whole && (
        <>
          {' '}
          <button type="button" className="board-log-more" onClick={() => setWhole(true)}>
            {tail.trim()}
          </button>
        </>
      )}
      {whole && (
        <ul className="board-log-changes">
          {changes.slice(1).map((c, i) => (
            <li key={i}>{c}</li>
          ))}
        </ul>
      )}
      <span className="board-log-when">
        <Ago at={line.at} />
        {line.version != null && ` · version ${line.version}`}
      </span>
      {line.why && <span className="board-log-why">{line.why}</span>}
    </li>
  );
}
