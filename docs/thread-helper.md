# Thread helper: Needs attention, earlier messages, update cards

The thread helper is the person's Assistant, acting with that person's rights. It does three things with threads,
and each one shows up where the person already looks.

## Needs attention

Threads that need the person are listed first in the threads sidebar and in the Inbox's Threads lane, by one rule
(`backend/inbox_threads.py`), not in [Needs you](tasks.md#needs-you), which holds only what is asked of them. A bot and
a person are read alike:

| Item | Listed when | Cleared when |
|---|---|---|
| **Mention** | A person or a bot @mentioned or asked them | They post in that thread after it, or it is deleted |
| **Reply** | A person or a bot replied to a message of theirs | They post in that thread after it |
| **Direct message** | A DM (a one-to-one or a migrated group DM) has a message past their read point that they may read and that is unread for them: from a person, addressed to them, or a bot's post in a group DM they are in. The Inbox lists a DM with one bot the same way; the sidebar counts that one on the bot's row in Team | They read the DM |
| **Held** | A write held for review (org rules, `org_rule_holds`) that they review, their own held post, or one their bot posted for them (the person its bot reports up to) | The reviewer sends or keeps it; the person withdraws it (keeps it blocked) |
| **Paused** | A thread's bot replies were held back by the loop guard (`TICO_THREAD_LOOP_GUARD`, 20 an hour by default for threads without a human post in the previous hour) | Held replies resume when a person posts or the rolling hour has room |

Bot posts that name nobody are activity, not attention. A message addressed to a person without an @ is unread in its
thread, not attention. A mention or a reply is listed in the sidebar and the Inbox's Threads lane, never in Needs you:
it is not a wait, so no task waits on it (a bot that needs a person's OK asks for one). The Inbox lists the
threads that bots alone raised for at most five a bot and twenty in all, newest first; the rest stay unread in Threads
and Catch up, and a thread the person pinned is always listed.
On a task, its thread is listed in Threads with its Dot until they post there. A paused thread is listed once, to the
people who can manage it.

The sidebar lists every thread item; none is cut. A held item is
listed to its reviewer and to the person its author bot reports up to. The reviewer sees the card with Send anyway and Keep
blocked. The person sees the text and Withdraw, which keeps the write blocked, and cannot release it. A peer does not
see it. Only the first person up the bot's chain reads its holds, not everyone above them (`org_rule_check.represented`).

The list moves live. A delivery to the person, a change in its state, their read point in a thread, and a hold created
or decided each write a change, so the list is read again.

**Email digest.** A person who follows a thread on **digest** (the thread's notify setting) gets one email an hour
that lists the threads with new unread messages for them, the same ones the thread counts (never their own or another bot's post): each title, its unread count and a link to the thread. The email
carries no message text and no author names. A title goes only for a thread the person can still read, checked
message by message when the email is sent, and nothing is sent when nothing is new. The person's **Email digests**
switch, under **Notifications** on their page, turns it off; what is unread waits until it is on again. The mail is
the Tico account issuer's, which mails only an address on the install's people list and holds each person to one
digest an hour. An install that does not sign in with a Tico account sends none.

**Browser notifications.** Off by default. Turn them on in the person's page under **Notifications**, then allow the
browser's prompt. While Tico is in the background, a new thread item sends one browser notification, once. The memory is
kept per person (their id). A live change and a refresh both check it, one after another, so an item notifies once.

## Unanswered questions and earlier messages

Tico posts no nudge in a thread for an unanswered question.

A bot's manager opens a Home's closed history from the Home's menu or its **Earlier messages** row.

## Update cards

Each update keeps its own page. It also posts one card in its author's Home: a single line (for example "Update,
2026-11-01") that links back to the update. The
update's body is never copied into the thread. The card is one message in that Home thread, so the Home's audience
reads it. The Home route (`GET /api/v2/threads/home/{actor}`, `tico_thread_home`) returns only the Home's header, with
no messages. The card comes from the Home thread's timeline (`GET /api/v2/threads/{thread_id}/timeline` with the Home's
id, or `tico_thread_show` with that id). The app's Home does not draw these cards; the update is read on the Updates
page.

The card is posted as the author, so a bot's card in its own Home does not wake that bot.

## Who can do what

- Needs attention: the person sees their own items only.
- Held writes: the reviewer and the person their bot reports to see the held item and its card. Only the reviewer
  sends one; the person may withdraw it.
- Update cards: the author's Home audience decides who reads them.
