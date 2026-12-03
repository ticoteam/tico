import { useDirectory } from '@/data';
import { stripTitleTags } from '@/lib/titleTags';
import './threads.css';

export function AgentWorkLine({ who }: { who: string }) {
  const work = useDirectory((directory) => {
    const agent = directory.byId[who];
    return agent?.working ? { title: agent.workingOn, waiting: agent.waiting ?? 0 } : null;
  });
  const title = work?.title && stripTitleTags(work.title);
  return (
    <div role="status" className="agent-work-line">
      {work && (
        <>
          <span title={title || undefined}>{title ? `Working on: ${title}` : 'Working on other work'}</span>
          {work.waiting > 0 && <span> · {work.waiting} waiting</span>}
        </>
      )}
    </div>
  );
}
