// What the routes and the shell use before a page's code loads: the reads, the address checks and the menu's
// pipelines. No components here: the first load imports this file, and a page comes through exports.ts with its route.
export { allTasksQuery, featuresPipeline, requestersQuery, inOrder, isFiltered, loadMore, pausedOf, pipelinesQuery, pipelineTasksQuery, shelfCountQuery, shelfQuery, stageCount, stagePriorityQuery, taskHitsQuery, useStageSort, flowCountQuery, flowCountStatusQuery, flowQuery, snoozeForYou, useFlowCountRefresh, useFlowListLive, tagsQuery, tagQuery, useThreadTasks } from './queries';
export { forYouRows, isNeedsYouRead, leaveNeedsYou, needsReady, needsYouIds, needsYouLeft, needsYouRows, needsYouTasks, needsYouWithout, settleNeedsYou, useNeedsYou, useNeedsYouDrawn, useNeedsYouRead, waitsOnMe, yoursFirst } from './needs';
export type { ForYouRow } from './needs';
export type { ApprovalItem, FlowTaskless, Requester } from './queries';
export type { Pipeline, Stage, TaskItem, Filters, Flow, FlowItem, FlowRequest, Sort } from './queries';
export { validateTasksSearch, filtersOf, sortOf, ALL_TASKS, LAST_PREF, VIEW_PREF } from './search';
export type { TasksSearch, View } from './search';
export { firstPipeline, tasksHome } from './home';

/** The tools of the list beside an open task (ListTools): a loader, not a component, so the first load carries only
    this line and the tools come in a chunk of their own (the search field, the filter and sort rows), without the board. */
export const loadListTools = () => import('./ListTools');

