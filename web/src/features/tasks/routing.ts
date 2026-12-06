// What the routes and the shell use before a page's code loads: the reads, the address checks and the menu's
// pipelines. No components here: the first load imports this file, and a page comes through exports.ts with its route.
export { inOrder, isFiltered, loadMore, pausedOf, pipelinesQuery, pipelineTasksQuery, shelfQuery, stageCount, stagePriorityQuery, taskHitsQuery, useStageSort, flowCountQuery, flowQuery, flowSnoozedAsksQuery, snoozeForYou, useFlowCountRefresh, useFlowListLive, tagsQuery, tagQuery, useThreadTasks } from './queries';
export { forYouItems, forYouRows, isNeedsYouRead, leaveNeedsYou, needsYouIds, needsYouLeft, needsYouRows, needsYouTasks, needsYouWithout, settleNeedsYou, snoozableRow, useForYouCount, useNeedsYou, useNeedsYouDrawn, useNeedsYouRead, waitsOnMe, yoursFirst, type ForYouRow } from './needs';
export type { ApprovalItem, FlowTaskless } from './queries';
export type { Pipeline, Stage, TaskItem, Filters, Flow, FlowItem, FlowRequest, Sort } from './queries';
export { validateTasksSearch, validateRoadmapSearch, filtersOf, sortOf, LAST_PREF, VIEW_PREF } from './search';
export type { TasksSearch, RoadmapSearch, View } from './search';
export { firstPipeline } from './home';
export { roadmapPipeline } from './roadmap';

/** The tools of the list beside an open task (ListTools): a loader, not a component, so the first load carries only
    this line and the tools come in a chunk of their own (the search field, the filter and sort rows), without the board. */
export const loadListTools = () => import('./ListTools');

/** The list's swipe sides (For you's Snooze, for Tico's tracker): a loader too, so the first load never carries them. */
export const loadSwipe = () => import('./swipe');
