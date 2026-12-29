//! What a completed turn still does once the hub has its result: its thread's cursor, its commits and its files. It is
//! saved with the result (`State::finish`), so a runner that stopped or died before the end, or that waited out a long
//! outage, does the rest when the result has gone (`Runner::pay_owed`).

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::env::Env;
use crate::runner::Runner;
use crate::sessions::{task_of, turn_lane, Checkout};
use crate::util::{log, text_of};

#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Owed {
    /// A thread and the message its cursor moves to: the next turn on it forwards only what the room said after this.
    pub cursor: Option<(String, String)>,
    /// The checkout the turn worked in, when its commits and files go out.
    pub checkout: Option<Checkout>,
}

impl Owed {
    /// As it is saved, or None when the turn owes nothing.
    pub(super) fn saved(&self) -> Option<String> {
        (self.cursor.is_some() || self.checkout.is_some())
            .then(|| serde_json::to_string(self).ok())
            .flatten()
    }
}

/// Whether a turn claimed as `later` worked where the turn of `attempt` left `left`: in the task's own worktree, or in
/// the bot's checkout, which every lane that is not a task's shares.
fn same_place(later: &Value, attempt: &Value, left: &Checkout) -> bool {
    let (lane, theirs) = (turn_lane(attempt), turn_lane(later));
    text_of(&later["bot"]) == text_of(&attempt["bot"])
        && if left.session.is_some() {
            theirs == lane
        } else {
            task_of(&theirs).is_empty()
        }
}

impl Runner {
    /// Push the turn's commits and publish its files, with `env`'s git credentials.
    pub(super) async fn send_checkout(&self, left: &Checkout, attempt: &Value, env: &Env) {
        let mut pushed = left.pushed;
        if left.push {
            if left.session.is_none() {
                self.publish(&text_of(&attempt["bot"]), &left.at, env).await;
            }
            pushed = self.finish_checkout(left, attempt, env).await;
        }
        let skipped: Vec<String> = left
            .skipped
            .iter()
            .map(|f| {
                std::path::Path::new(f)
                    .strip_prefix(&left.at)
                    .map_or_else(|_| f.clone(), |r| r.display().to_string())
            })
            .collect();
        // Its reports and artifacts as Tico files.
        crate::files_publish::after_turn(
            &self.state,
            &self.client,
            attempt,
            &left.at,
            pushed,
            &skipped,
        )
        .await;
    }

    /// The cursor a recovered run owes, moved before another turn can start on its thread.
    pub(crate) async fn move_owed_cursor(&self, aid: &str) -> Result<(), String> {
        let id = aid.to_string();
        self.state
            .off(move |s| {
                let owed = s.owed(&id)?.and_then(|o| serde_json::from_str(&o).ok());
                if let Some(Owed {
                    cursor: Some((thread, message)),
                    ..
                }) = owed
                {
                    s.cursor(&thread, Some(&message))?;
                }
                Ok(())
            })
            .await
    }

    /// Do what runs whose result the hub has still owe. One pass at a time; what cannot be done now stays for the next.
    pub(crate) async fn pay_owed(&self) {
        let Ok(_one) = self.paying.try_lock() else {
            return;
        };
        let owing = match self.state.off(|s| s.owing()).await {
            Ok(owing) => owing,
            Err(e) => {
                return log(&format!(
                    "Tico runner: could not read unfinished pushes ({e})"
                ))
            }
        };
        for (aid, claim, owed) in owing {
            if self.stopping() {
                return;
            }
            if self.active.lock().unwrap().contains(&aid) {
                continue; // its own turn is doing it
            }
            let attempt: Value = serde_json::from_str(&claim).unwrap_or_default();
            let owed: Owed = serde_json::from_str(&owed).unwrap_or_default();
            if let Some(left) = owed.checkout.filter(|left| left.at.is_dir()) {
                if !self.send_late(&aid, left, &attempt).await {
                    continue;
                }
            }
            let _ = self.state.off(move |s| s.paid(&aid)).await;
        }
    }

    /// `send_checkout` for a turn that is over: false when it has to be tried again.
    async fn send_late(&self, aid: &str, mut left: Checkout, attempt: &Value) -> bool {
        let bot = text_of(&attempt["bot"]);
        // No turn may be working in the checkout. One that starts now waits for the lane, as it does for a turn.
        let Ok(_lane) = self.lanes.lane(&bot, &turn_lane(attempt)).try_lock_owned() else {
            return false;
        };
        let checkout = self.lanes.try_checkout(&bot);
        if left.session.is_none() && checkout.is_none() {
            return false;
        }
        let id = aid.to_string();
        let Ok(later) = self.state.off(move |s| s.claimed_after(&id)).await else {
            return false;
        };
        // A later turn there pushes these commits with its own when it completes. If it did not, what it committed was
        // never looked through for secrets, so nothing goes from here.
        if later
            .iter()
            .filter_map(|claim| serde_json::from_str::<Value>(claim).ok())
            .any(|claim| same_place(&claim, attempt, &left))
        {
            return true;
        }
        let granted = self.tokens.get(&self.client, json!({"bot": bot})).await;
        if granted
            .as_ref()
            .is_err_and(|e| e.status == 401 || !e.refused())
        {
            return false;
        }
        let push = self.push_env(&bot, granted);
        left.push &= push.is_some();
        log(&format!(
            "Tico runner: {bot}: finishing what run {aid} left when the runner stopped or the hub was away"
        ));
        let env = push
            .as_ref()
            .map_or_else(crate::env::process_environment, |p| p.env.clone());
        self.send_checkout(&left, attempt, &env).await;
        true
    }
}
