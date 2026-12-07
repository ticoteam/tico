// The shared pieces every page kind is made of. Page builders use these to fill slots; the kinds use them for layout.
export { FrameButtons, PageHead, type PageHeadProps } from './PageHead';
export { EditableTitle, type EditableTitleProps } from './EditableTitle';
export { PageTabs, type PageTabsProps } from './PageTabs';
export { FilterRow, type FilterRowProps, type FilterChip } from './FilterRow';
export { PageBody, type PageBodyProps } from './PageBody';
export { Section, type SectionProps } from './Section';
export { PageMore, type PageMoreProps } from './PageMore';
export { SidePanel, PanelSlot, PanelHost, usePagePanelOpen, type SidePanelProps } from './SidePanel';
export { FiguresStrip, type FiguresStripProps } from './FiguresStrip';
export { Page, StateBody, SkRows, headFills, type PageProps, type PageKind, type StateBodyProps } from './Page';
export { ReadFault, needsRetry, faultHides, type ReadFaultProps, type FailedRead } from './ReadFault';
