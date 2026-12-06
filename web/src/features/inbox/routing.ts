// What the shell reads of the Inbox (its count, for the menu and Tico's chips; who asks on the card on screen, for the
// desk's Team column): no components, so the first load does not carry the page.
export { inboxCountQuery, countText, type InboxCount } from './queries';
export { useInboxAsker } from './asker';
