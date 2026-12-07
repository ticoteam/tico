import { createContext, use } from 'react';

/** What the desktop's desk tells the parts it holds: whether Tico's column is hidden (the Workspace maximized, or a
    teammate's view), the way back to it, the way to put the Workspace's page away, and whether the Inbox is the page
    the Workspace holds. Outside the desk (a phone, tests) there is none. */
export interface DeskControls {
  /** Tico's column is hidden: the Workspace is maximized, or a teammate's view takes both middle columns */
  parked: boolean;
  /** the Inbox is the Workspace's page (the dock lights its Inbox) */
  inbox: boolean;
  /** Tico's column back: restores a maximized Workspace, or leaves a teammate's view */
  home: () => void;
  /** Puts the Workspace's page away: the Workspace shows Team (`/`) again */
  closePage: () => void;
}

export const DeskContext = createContext<DeskControls | null>(null);
export const useDesk = () => use(DeskContext);
