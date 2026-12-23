// Plain helpers: no React, no fetch, nothing from outside lib/.
export { agentWords, isTico, TICO_NAME, unnamedWords } from './actors';
export { besideThread, chatActor, chatAddress } from './chat';
export { fileKind, type FileKind } from './fileKind';
export { fmtAge, fmtCount, fmtDate, fmtHours, fmtMoney, fmtShortCount, fmtStamp, fmtWhen, type When } from './format';
export { newId } from './ids';
export { poll } from './poll';
export { tabId } from './tab';
export { stripTitleTags } from './titleTags';
export { boardSearch, changeBoardSearch, closeTask, forgetPlaces, FROM_LIST, FROM_NEEDS_YOU, hearPlaces, heldRow, holdList, holdRow, keepRows, keepTop, keptOrder, keptRows, listShown, NEEDS_YOU, nextInList, noteList, notePlace, openedFromList, openedFromNeedsYou, othersListed, OVER_PAGE, type ListRow, type Steps } from './places';
export { changeWords, coldOf, coldPage, isTaskKey, messageOfHash, openOf, pageSearch, withOpen, type TaskOpen, type TaskWords } from './taskAddress';
export { stepBackIs, watchSteps } from './backTo';
export { csvRows, delimiterOf } from './csv';
export { decodePart } from './decode';
export { FRAME_POLICY, safeFrame } from './safeFrame';
export { decodeWords, firstLines, parseEml, parseIcs, parseVcf, stripAnsi, type Contact, type Invite, type Mail } from './smallFiles';
export { isFolder, zipEnd, zipEntries, ZIP_DIR_MAX, ZIP_TAIL, type ZipEnd, type ZipEntry } from './zip';
export { hearListClicks, openTasksOver } from './openOver';
export { hasOpenModal, isComposing, keepPlace, OPEN_DIALOG_SELECTOR, OPEN_MODAL_SELECTOR, watchKeyboard, type Keys } from './keyboard';
