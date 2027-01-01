// One conversation for Tico's sheet, a second chat, a thread, a task's chat and an agent's page.
import './conversation.css';

export { Conversation, SideHead, TicoDot, type ConversationProps } from './Conversation';
export { Composer, withFiles, type ComposerProps } from './Composer';
export { readDraft, writeDraft } from './drafts';
export { AimContext, aimWords, useAimBox, type Aim, type AimChanges } from './aim';
export { mentionText } from './mentions';
export { Message, LiveRow, ReplyLine, type MessageProps } from './Message';
export { replyingRows, useReplying, type Answering, type ShownIn } from './replying';
export { ChatBones, MessageBones } from './Bones';
export { ChatFault, chatGone } from './ChatFault';
export { SessionLine, type Session } from './Session';
export { StatusDots, useDoneLines, useDoneReading } from './StatusDots';
export { GroupLine, BlockerLine, type FeedGroup, type FeedBlocker, type FeedLine } from './FeedLines';
export { clock, dayKey, dayLabel } from './dates';
export { useToday } from './useToday';
export { DidLine, type DidLineProps } from '@/kit/DidLine';
export { Outline, jumpTo, onJump, type OutlineProps } from './Outline';
export { activityQuery, watchThread, dropRun, liveQuery, waitsQuery, rootOf, rowsOf, seedRun, timelineQuery, timelineKey, ticoRoomQuery, readTicoInfo, sendFailure, sendMessage, sendToDm, markRead, type TicoInfo, type TaskSend, type ThreadActivity } from './queries';
export { tasksIn } from './tasksIn';
export { windowOf, type StreamWindow } from './window';
export { FileRefCard, PageCard } from './Rich';
export { LivePage, liveSrc, LIVE_SANDBOX } from './LivePage';
export { AppActSheet } from './AppActSheet';
export { CompactRuleBreaks, RuleCheck, answerLine } from './RuleBreaks';
export { agentWords } from '@/lib/actors';
export { CHAIN_VISIBLE_TEXT, TAINTED_PRIVATE_TEXT, VisibilityChip, visibilityText, type VisibilitySource } from './VisibilityChip';
export type { Variant, ChatMessage, LiveRun, BotWait, RuleBreak, StreamAsk, StreamLine } from './types';
export type { TimelineView } from '@/live';
export type { FromPage } from '@/shell/pageOwner';
/** A `messages` event of the stream, as a page that watches a thread (watchThread) gets it. */
export type { MessageEvent as ThreadMessage } from '@/live';
