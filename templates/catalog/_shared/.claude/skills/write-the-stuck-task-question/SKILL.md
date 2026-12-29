---
name: write-the-stuck-task-question
description: Write the one question a person must reply to to unblock a stopped task, naming the task, the stage, what is missing and the options, so they can answer in one line.
metadata:
  function: tico
---
# Write the stuck task question

When to use: when only a person can decide what happens to a stopped task, such as closing a task they asked for or
choosing between two owners.

Steps:
1. One sentence, readable on its own: the task, its stage, what is missing and what you need decided.
2. Write the options you would accept into the message, so they can pick one: "Reassign it, close it, or tell me what to do?"
3. Ask it on the task: `tico task comment <id> "@<person> <the question>"`. Their reply wakes you once.
4. When the reply comes, make the decision it names, with their reply as the reason. A reply on the task that says
   "close this", "snooze it" or "give it to ..." is them doing it: run that change on this task with
   `--on-behalf-of turn`, but only when their own reply plainly asks for it; when it is unclear ("close this?"),
   ask one question in the thread. Say it is done only once the change is made: an answer with `needs_confirm`
   changed nothing yet, so tell them a Confirm card waits for them. Never send them to a button or another chat.

Checks before you finish:
- One open question per task.
- The question names no person as the cause.
- It fits in one line, under 40 words.
