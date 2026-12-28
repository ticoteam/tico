import { lazyRetry } from '@/kit/lazyRetry';

// One open task, everywhere it appears. The only file other code imports from this feature.
/** A task open over any page (`?task=`): drawn by the root, its code (the task's page, its chat, its files) loaded the
    first time one opens. */
export const TaskModal = lazyRetry(() => import('./TaskModal').then((m) => ({ default: m.TaskModal })));
export { loadTask, taskRefQuery, taskDetailQuery, taskAddress } from './routing';
export { useApprovals, approvalCard, type ApprovalScope } from './ThreadCards';
export { AnswerDone, AnswerFrom, AskCard, AskSlot, useAnswering } from './AskCard';
export { ActionShown, Decision, RuleShown } from './Answer';
export { HeldBox, holdName } from './Held';
export { holdQuery, othersHeld, type Hold } from './holds';
export {
  addressesOf,
  answerAsk,
  answerKey,
  askKey,
  companyPauseQuery,
  decisionShownQuery,
  declineAccess,
  emailSendQuery,
  grantAccess,
  grantKeyDrop,
  moveTask,
  resumeCompany,
  saveKey,
  sendStateQuery,
  type AnswerKey,
  type BoundAction,
  type BoundRule,
  type EmailFile,
  type TaskData,
} from './queries';
export {
  askOf,
  changesAskedOf,
  decisionName,
  effectOf,
  emailOf,
  failedToast,
  heldUntil,
  personOf,
  reviewHref,
  reviewOf,
  targetOf,
  thingsOf,
} from './model';
export { stepsOf } from './shell';
export { SNOOZES } from './snoozes';
export { ChatApprovals, usePinnedBy } from './ChatApprovals';
export { followSend, SendMark, TaskSend } from './sending';
export { accessDone, keyDropDone, RequestCard, requestFrom, requestTitle } from './Requests';
export { questionLine } from './waits';
export { fixHref, lineFor, StatusLine } from './StatusLine';
