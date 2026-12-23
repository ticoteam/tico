export { Frame, foldSheet } from './Frame';
export type { FrameProps, AgentBar } from './Frame';
export { pageAt, fromPage, useBarFold, barFolded, type PageAt, type FromPage } from './pageOwner';
export { Sheet, SheetHead, StripSlotContext, useSheet, useSheetOpen, useStripSlot } from './Sheet';
export { PageFault } from './PageFault';
export { tabTitle, useTabTitle } from './title';
export { TrailContext, TrailWaits, trailOf, trailWaits, upOf, useTrail, type TrailPart, type TrailNames } from './Trail';
export { openRecentViews } from './Recent';
export type { SheetProps, SheetHeadProps, SheetControls, StripSlot } from './Sheet';
export { Menu, MateLive, MateRecent } from './Menu';
export type { MenuProps, MenuNode, MenuTeam, MenuMate, MenuCompany, MenuCounts, MenuRowId } from './Menu';
export { orgTree, type OrgNode } from './orgTree';
export { useDesk, type DeskControls } from './desk/context';
export { type DeskParts } from './desk/Desk';
export { DeskRail, type DeskRailProps } from './desk/Rail';
export { SectionStrip, type SectionStripProps } from './desk/SectionStrip';
export { RailTeam, TeamColumn, type TeamProps } from './desk/Team';
export { byUrgency, pingsOf, sectionPageOf, type Ping } from './desk/model';
export { useArrangement, arrangementFor, isTeammate } from './arrangement';
export { layout, modeFor, press, forwardFor, openCount, C, SPEC, ARR, TICO_MARK } from './layout';
export type { Arrangement, ArrangementSpec, Saved, SheetId, SheetLayout, SheetState, Layout } from './layout';
export { resetSheetSizes } from './memory';
export { useCompanies, type Company } from './companies';
export { TitleBar, type TitleBarProps } from './TitleBar';
export { installHistoryKeys } from './historyNav';
export {
  desktop,
  desktopApp,
  isCallWindow,
  markDesktop,
  openCallWindow,
  reportToDesktop,
  useCallWindow,
  watchCallWindow,
  callWindowControls,
  type DesktopApp,
  type DesktopSelf,
  type UpdateState,
  type CallWindowNow,
} from '@/desktop';
