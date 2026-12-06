import { createContext, use } from 'react';

/** What the chat-first desktop tells the parts it holds: whether Tico's chat is parked (a page, a teammate's chat or a
    call stands in its place, and its thread's tile in the dock shows that), the way back to it, the way to put the
    panel away, and whose chat stands in Tico's place. Outside the desk (a phone, tests) there is none. */
export interface DeskControls {
  parked: boolean;
  /** the Inbox is the mode: its deck in Tico's place (the dock lights Inbox, the Team column who asks) */
  inbox: boolean;
  /** Back to Tico's chat: closes the chat or the wide page in its place, keeping a page open beside it. */
  home: () => void;
  /** Puts the panel's page away, keeping a chat in Tico's place. */
  closePage: () => void;
  /** the chat in Tico's place (`?chat=`), its teammate marked in the Team column */
  chat?: string;
  /** a teammate's own page (`/team/<who>`) is open: a teammate's row opens their chat over the company's root */
  onPage: boolean;
  /** a wide page (Tasks, a call) is in Tico's place: a teammate's row opens their chat over the root too */
  wide: boolean;
}

export const DeskContext = createContext<DeskControls | null>(null);
export const useDesk = () => use(DeskContext);
