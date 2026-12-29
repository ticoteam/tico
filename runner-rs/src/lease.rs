//! Lease renewal on a thread of its own. A turn's lease is what tells the hub its run is alive, so its renewal must
//! not wait for a free async worker: the runner's runtime has two, and synchronous work on them (a checkout's secret
//! scrub, git, the state database) could hold both. On Oct 17-18 eight finished turns stopped renewing right after
//! the model's last word, their leases lapsed and the hub let the jobs go before the results came in (Dev 242).
//! Renewals run on one current-thread runtime on a dedicated OS thread, with an HTTP client of their own, so a
//! connection is never shared between the two runtimes.

use std::sync::atomic::Ordering;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use serde_json::json;
use tokio::runtime::Handle;

use crate::client::Client;
use crate::events::Renewals;
use crate::execute::Flags;
use crate::wire::{decode, RenewAnswer};

/// The lease thread's runtime, started on first use and kept for the life of the process.
pub(crate) fn handle() -> &'static Handle {
    static HANDLE: OnceLock<Handle> = OnceLock::new();
    HANDLE.get_or_init(|| {
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::Builder::new()
            .name("tico-lease".into())
            .spawn(move || {
                let rt = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .expect("lease runtime");
                tx.send(rt.handle().clone()).expect("lease handle");
                rt.block_on(std::future::pending::<()>());
            })
            .expect("lease thread");
        rx.recv().expect("lease runtime started")
    })
}

/// Renew `aid` every `every`, and whenever the server asks (`hints`), on the lease thread until the turn is done; abort
/// the handle to stop it sooner. A Stop comes only in a renewal's answer: a hint makes that renewal happen now, and one
/// that never arrives leaves it to the clock.
pub(crate) fn spawn(
    client: &Client,
    aid: String,
    flags: Arc<Flags>,
    every: Duration,
    hints: Renewals,
) -> tokio::task::JoinHandle<()> {
    handle().spawn(renew_loop(client.detached(), aid, flags, every, hints))
}

/// A definite answer about the attempt ends the turn; an unreachable hub does not.
async fn renew_loop(
    client: Client,
    aid: String,
    flags: Arc<Flags>,
    every: Duration,
    mut hints: Renewals,
) {
    loop {
        tokio::select! {
            _ = tokio::time::sleep(every) => {}
            _ = hints.asked() => {}
            _ = flags.done_notify.notified() => return,
        }
        if flags.done.load(Ordering::SeqCst) {
            return;
        }
        let before = Instant::now();
        let renewed = client
            .post(&format!("attempts/{aid}/renew"), &json!({}), None)
            .await;
        match renewed.and_then(decode::<RenewAnswer>) {
            Ok(reply) => {
                let lease = reply.lease_seconds.unwrap_or(60.0);
                *flags.deadline.lock().unwrap() =
                    before + Duration::from_secs_f64((lease - 10.0).max(0.0));
                if reply.stop == Some(true) {
                    // A person pressed Stop, or the bot was quarantined (its `stop_reason`): the turn is interrupted
                    // and reported as interrupted, not lost.
                    if let Some(why) = reply.stop_reason.filter(|why| !why.is_empty()) {
                        *flags.stop_reason.lock().unwrap() = Some(why.to_string());
                    }
                    flags.stop();
                }
            }
            Err(e) if e.refused() => {
                flags.lose();
                return;
            }
            Err(_) => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicBool;
    use std::sync::Mutex;
    use tokio::sync::Notify;

    fn flags() -> Arc<Flags> {
        Arc::new(Flags {
            lost: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
            ended: AtomicBool::new(false),
            stop_reason: Mutex::new(None),
            done: AtomicBool::new(false),
            harness_allocated: Arc::new(AtomicBool::new(false)),
            start_acknowledged: AtomicBool::new(false),
            granted: Mutex::new(None),
            done_notify: Notify::new(),
            deadline: Mutex::new(Instant::now()),
            tool_ran: std::sync::atomic::AtomicBool::new(false),
        })
    }

    /// The hub, served from a thread of its own so blocking the runner's workers cannot stall it.
    fn hub(replies: Vec<(u16, &'static str)>) -> (String, Arc<Mutex<Vec<String>>>) {
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            rt.block_on(async move {
                tx.send(crate::client::tests::serve(replies).await).unwrap();
                std::future::pending::<()>().await
            });
        });
        rx.recv().unwrap()
    }

    #[test]
    fn a_stop_with_a_reason_stops_the_turn_with_that_reason_and_does_not_lose_the_lease() {
        // Dev 573: a quarantined bot's renewal is a Stop with the quarantine's reason, not a stale lease.
        let stop = r#"{"lease_until":"x","lease_seconds":90,"stop":true,"stop_reason":"Quarantined: 10 refusals today, resumes about 10:05 UTC"}"#;
        let (url, _) = hub(vec![(200, stop); 4]);
        let client = Client::new(&url, "runner-token", 5, 0).unwrap();
        let flags = flags();
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let renewer = spawn(
                &client,
                "a3".into(),
                flags.clone(),
                Duration::from_millis(20),
                crate::events::Events::new().renewals("ops"),
            );
            tokio::time::timeout(Duration::from_secs(2), async {
                while !flags.stopped.load(Ordering::SeqCst) {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("renewal did not stop the turn");
            renewer.abort();
        });
        assert!(!flags.lost.load(Ordering::SeqCst) && flags.ended.load(Ordering::SeqCst));
        assert_eq!(
            flags.stop_reason.lock().unwrap().as_deref(),
            Some("Quarantined: 10 refusals today, resumes about 10:05 UTC")
        );
    }

    #[test]
    fn a_stop_is_acted_on_when_the_server_hints_and_on_the_clock_when_no_hint_can_come() {
        let stop = r#"{"lease_until":"x","lease_seconds":90,"stop":true}"#;
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        // (the stream is up, the next renewal by the clock)
        for (up, every) in [
            (true, Duration::from_secs(600)),
            (false, Duration::from_secs(2)),
        ] {
            let (url, seen) = hub(vec![(200, stop); 4]);
            let client = Client::new(&url, "runner-token", 5, 0).unwrap();
            let (events, flags) = (crate::events::Events::new(), flags());
            rt.block_on(async {
                let renewer = spawn(
                    &client,
                    "a5".into(),
                    flags.clone(),
                    every,
                    events.renewals("ops"),
                );
                let hint = |bot| {
                    let frame = json!({"seq": 7, "kind": "renew", "bots": [bot]});
                    events.dispatch("runner", Some("7".into()), &frame, false);
                };
                if up {
                    events.dispatch("ready", None, &json!({"seq": 1}), false);
                    hint("finance");
                }
                // Neither another bot's hint nor a stream that is down renews before the clock.
                tokio::time::sleep(Duration::from_millis(200)).await;
                assert!(seen.lock().unwrap().is_empty(), "stream up: {up}");
                assert!(!flags.stopped.load(Ordering::SeqCst));
                if up {
                    hint("ops");
                }
                tokio::time::timeout(Duration::from_secs(20), async {
                    while !flags.stopped.load(Ordering::SeqCst) {
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .unwrap_or_else(|_| panic!("the turn was not stopped (stream up: {up})"));
                renewer.abort();
            });
        }
    }

    #[test]
    fn a_definite_refusal_ends_the_renewals_and_marks_the_lease_lost() {
        let (url, seen) = hub(vec![(
            409,
            r#"{"error":{"code":"stale_lease","detail":"Lease expired","retryable":false}}"#,
        )]);
        let client = Client::new(&url, "runner-token", 5, 0).unwrap();
        let flags = flags();
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let renewer = spawn(
                &client,
                "a2".into(),
                flags.clone(),
                Duration::from_millis(20),
                crate::events::Events::new().renewals("ops"),
            );
            tokio::time::timeout(Duration::from_secs(5), renewer)
                .await
                .expect("renewer ended")
                .unwrap();
        });
        assert!(flags.lost.load(Ordering::SeqCst));
        assert_eq!(seen.lock().unwrap().len(), 1);
    }

    #[test]
    fn an_answer_that_is_not_the_hubs_does_not_cost_a_running_turn_its_lease() {
        // A proxy's page in front of a restarting hub, then the hub itself.
        let (url, seen) = hub(vec![
            (200, "<html>Back in a moment</html>"),
            (200, r#"{"lease_until":"x","lease_seconds":90}"#),
        ]);
        let client = Client::new(&url, "runner-token", 5, 0).unwrap();
        let flags = flags();
        let before = *flags.deadline.lock().unwrap();
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let renewer = spawn(
                &client,
                "a4".into(),
                flags.clone(),
                Duration::from_millis(20),
                crate::events::Events::new().renewals("ops"),
            );
            tokio::time::timeout(Duration::from_secs(5), async {
                while *flags.deadline.lock().unwrap() == before {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("the lease was not renewed after the page");
            renewer.abort();
        });
        assert!(!flags.lost.load(Ordering::SeqCst));
        assert!(seen.lock().unwrap().len() >= 2);
    }
}
