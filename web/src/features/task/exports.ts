import { lazyRetry } from '@/kit/lazyRetry';

// One open task, everywhere it appears. The only file other code imports from this feature.
/** A task open over any page (`?task=`): drawn by the root, its code (the task's page, its chat, its files) loaded the
    first time one opens. */
export const TaskModal = lazyRetry(() => import('./TaskModal').then((m) => ({ default: m.TaskModal })));
export { loadTask, taskRefQuery, taskDetailQuery, taskAddress } from './routing';
export { useApprovalCards, approvalCard, type ApprovalScope } from './ThreadCards';
export { AnswerDone, AnswerFrom, AskCard, AskSlot } from './AskCard';
export { Decision } from './Answer';
export { HeldBox } from './Held';
export { holdQuery } from './holds';
export { grantAccess, declineAccess, answerAsk, askKey, moveTask, type AnswerKey } from './queries';
export { askOf, reviewHref, targetOf, thingsOf } from './model';
export { stepsOf } from './shell';
export { ChatApprovals, usePinnedBy } from './ChatApprovals';
export { SendMark, TaskSend } from './sending';
export { RequestCard, requestFrom, requestTitle } from './Requests';
export { questionLine } from './waits';
export { lineFor, StatusLine } from './StatusLine';
