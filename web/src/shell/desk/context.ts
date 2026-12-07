import { createContext, use } from 'react';

/** What the desktop's desk tells the parts it holds: whether the stage holds something other than the Assistant (a
    page, a thread, or a teammate's view over it), whether that is the Inbox, and the way back to the Assistant. Outside
    the desk (a phone, tests) there is none. */
export interface DeskControls {
  /** the stage holds a page, a thread or a teammate's view, not the Assistant */
  parked: boolean;
  /** the Inbox is the stage's page (the rail lights its Inbox) */
  inbox: boolean;
  /** the Assistant in the stage (`/`) */
  home: () => void;
}

export const DeskContext = createContext<DeskControls | null>(null);
export const useDesk = () => use(DeskContext);
