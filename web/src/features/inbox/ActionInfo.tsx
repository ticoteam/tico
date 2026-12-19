import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Popover } from '@/kit/Popover';
import type { CardActionGuide } from './actions';

/** One single (i) indicator in the Inbox triage bar explaining every icon action and swipe gesture for the current card. */
export function CardActionInfo({ guide }: { guide: CardActionGuide }) {
  return (
    <Popover
      side="top"
      align="start"
      className="ibx-guide-pop"
      label={guide.title}
      trigger={<IconButton icon="info" label="What these actions do" quiet className="ibx-guide-btn" />}
    >
      <p className="ibx-info-title">{guide.title}</p>
      <ul className="ibx-guide-list">
        {guide.rows.map((row) => (
          <li key={row.label} className="ibx-guide-row">
            <Icon name={row.icon} />
            <div className="ibx-guide-text">
              <div className="ibx-guide-head">
                <strong>{row.label}</strong>
                {row.gesture && <span className="ibx-guide-gest">{row.gesture}</span>}
              </div>
              <p>{row.body}</p>
            </div>
          </li>
        ))}
      </ul>
      {guide.note && <p className="ibx-guide-note">{guide.note}</p>}
    </Popover>
  );
}
