import type { ComponentProps, ReactNode } from 'react';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import './OfflineBar.css';

export type NavNoteProps = {
  icon: ComponentProps<typeof Icon>['name'];
  /** The note's one line, in bold. */
  title: string;
  /** Under the title: a line of detail, or one action. */
  children?: ReactNode;
  /** A close mark at the right, for a note the person may put away. */
  onDismiss?: () => void;
};

/** A note at the foot of the menu (pages/15-start/start.css .nav-note): one notice for the app. */
export function NavNote({ icon, title, children, onDismiss }: NavNoteProps) {
  return (
    <div className="nav-note" role="status">
      <Icon name={icon} />
      <div>
        <b>{title}</b>
        {children}
      </div>
      {onDismiss && <IconButton icon="close" label="Dismiss" size="sm" quiet onClick={onDismiss} />}
    </div>
  );
}

export type OfflineBarProps = {
  /** Changes made while offline that will send on reconnect. */
  held: number;
};

/** "Offline · reconnecting", and how many changes wait to send: one slim line. The shell draws exactly one, while
    `useLiveStatus()` is 'offline', in the slot `useOfflineSlot()` names (above the box being typed in, else above the
    phone's bar of icons), else in the menu's foot. */
export function OfflineBar({ held }: OfflineBarProps) {
  const words = ['Offline', 'reconnecting', held === 1 ? '1 change to send' : held > 1 ? `${held} changes to send` : ''];
  return (
    <div className="offbar" role="status">
      <Icon name="offline" />
      <span>{words.filter(Boolean).join(' · ')}</span>
    </div>
  );
}
