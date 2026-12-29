//! A running turn's traffic with the hub: the outbox posted as events land, a person's inputs steered into the turn
//! or carried to the next, and a Claude voice session's questions and answers.

use std::collections::BTreeMap;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::sync::Notify;

use crate::client::ApiError;
use crate::drive::Drive;
use crate::hosts::claude::{ClaudeHost, ClaudeProcess, TurnUsage};
use crate::hosts::{self, Host, HostError};
use crate::pieces::Pieces;
use crate::runner::{describe, Runner};
use crate::util::{log, text_of};

use super::voice::{voice_answer, voice_question};
use super::{
    input_text, unstopped, voice, Fail, Flags, Meter, VOICE_CONTEXT_TOKENS, VOICE_INTERRUPT_WAIT,
};

impl Runner {
    /// Posts the outbox as events land, paced by crate::upload_pace: the turn's first text and every control event
    /// at once, later deltas together once the load-aware window, their age or their size says so. Every row still
    /// goes up once, in order, through `flush`.
    pub(crate) async fn stream_loop(
        self: Arc<Self>,
        aid: String,
        wake: Arc<Notify>,
        flags: Arc<Flags>,
    ) {
        let mut active = crate::upload_pace::Active::new(&self.upload_load);
        let bounds = self.upload_bounds;
        let mut pacer = crate::upload_pace::Pacer::default();
        // When to look at the outbox again without a new event: its rows' due time, or None to wait for one.
        let mut due: Option<Instant> = None;
        loop {
            match due {
                None => wake.notified().await,
                Some(at) => {
                    tokio::select! {
                        _ = wake.notified() => {}
                        _ = tokio::time::sleep_until(at.into()) => {}
                    }
                }
            }
            if flags.done.load(Ordering::SeqCst) {
                return;
            }
            let waiting = self.state.outbox.waiting(&aid);
            // A voice call's text is never paced: speech waits on each sentence.
            let shown = !self.unpaced.lock().unwrap().contains(&aid)
                && self.first_posted.lock().unwrap().contains(&aid);
            let now = Instant::now();
            // Counted in before the window is taken, so a turn that starts streaming paces with itself included.
            let recheck = active.update(now, waiting.count > 0, pacer.last_post());
            due = pacer.due(
                now,
                &waiting,
                shown,
                self.upload_load.window(&bounds),
                &bounds,
            );
            if due.is_none_or(|at| at > now) {
                due = match (due, recheck) {
                    (Some(a), Some(b)) => Some(a.min(b)),
                    (a, b) => a.or(b),
                };
                continue;
            }
            // A failed post leaves the events in the outbox; they are tried again a second later (or by the drive
            // loop's 1 s pass), not on every event (service.py drive). Events that landed meanwhile woke `wake`.
            let ok = self.flush(&aid).await.is_ok();
            pacer.posted(Instant::now(), ok);
            due = Some(Instant::now());
        }
    }

    pub(super) async fn voice_inputs(&self, aid: &str, phase: &str) -> Result<Value, Fail> {
        let key = format!("voice-input:{}", uuid::Uuid::new_v4());
        let path = format!("attempts/{aid}/inputs?voice={phase}");
        let mut answer = self.client.post(&path, &json!({}), Some(&key)).await?;
        Ok(answer["call_voice"].take())
    }

    pub(super) async fn claude_voice_session(
        &self,
        d: &Drive<'_>,
        claude: &ClaudeHost,
        call_id: &str,
        primer: &str,
        mut notes_stamp: String,
        meter: &mut Meter,
    ) -> Result<(), Fail> {
        let mut inputs = self.events.voice_inputs();
        let state = self.voice_inputs(d.aid, "busy").await?;
        if state.is_null() || state["closed"] == true {
            return Ok(());
        }
        unstopped(d.flags)?;
        let mut resident =
            ClaudeProcess::spawn(claude, d.thread, d.effort, d.aid, "voice session")?;
        resident.send_turn(primer).await?;
        let mut warming = true;
        let mut active: Option<String> = None;
        let mut last = String::new();
        let mut interrupt_at: Option<tokio::time::Instant> = None;
        let mut restart = None;
        let mut spoken = String::new();
        let mut model = String::new();
        let mut text_block = false;
        let mut clock = voice::VoiceClock::default();
        // The poll runs beside the session's output, so a slow poll never holds back a frame.
        let mut input_poll = None;
        let mut poll_began = Instant::now();
        let mut pieces = Pieces::new(&self.state, d);
        loop {
            if let Some(grace) = restart.take() {
                input_poll = None;
                resident.stop(grace).await?;
                let state = self.voice_inputs(d.aid, "restart").await?;
                if state.is_null() || state["closed"] == true {
                    return Ok(());
                }
                let fresh = state["primer"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| Fail::runtime("The call did not supply a fresh primer"))?;
                notes_stamp = text_of(&state["notes_stamp"]);
                unstopped(d.flags)?;
                resident.restart(Some(fresh)).await?;
                warming = true;
            }
            tokio::select! {
                frame = resident.next_event() => {
                    let frame = match frame {
                        Ok(frame) => frame,
                        Err(_) if interrupt_at.take().is_some() => {
                            meter.add(&resident.take_usage().tokens);
                            active = None;
                            restart = Some(Duration::ZERO);
                            continue;
                        }
                        Err(error) => {
                            meter.add(&resident.take_usage().tokens);
                            return Err(error.into());
                        }
                    };
                    if hosts::claude::ends_turn(&frame) {
                        let TurnUsage { context_tokens: context, tokens } = resident.take_usage();
                        meter.add(&tokens);
                        let canceled = interrupt_at.take().is_some();
                        if frame["is_error"] == true && !canceled {
                            return Err(Fail::runtime(text_of(&frame["result"])));
                        }
                        // The busy read leaves pending utterances for the first ready read.
                        if warming || canceled {
                            inputs.refresh();
                        }
                        warming = false;
                        let Some(turn) = active.take() else { continue };
                        if !canceled {
                            clock.text();
                            let answer = text_of(&frame["result"]);
                            let answer = voice_answer(&spoken, &answer);
                            self.voice_event(d, &mut pieces, "message", json!({
                                "voice_turn": turn, "text": answer, "model": model, "final": true,
                                "timing": clock.json(),
                            })).await?;
                        }
                        if context >= VOICE_CONTEXT_TOKENS {
                            restart = Some(Duration::from_millis(250));
                        }
                    } else if let Some(turn) = active.as_ref().filter(|_| interrupt_at.is_none()) {
                        clock.frame();
                        if frame["type"] == "assistant" && frame["parent_tool_use_id"].is_null() {
                            model = text_of(&frame["message"]["model"]);
                        }
                        if let Some(text) = hosts::claude::voice_delta(&frame) {
                            clock.text();
                            text_block = true;
                            spoken.push_str(text);
                            self.voice_event(d, &mut pieces, "delta", json!({"voice_turn": turn, "text": text})).await?;
                        } else if frame["type"] == "stream_event" && frame["parent_tool_use_id"].is_null()
                            && frame["event"]["type"] == "content_block_stop" && std::mem::take(&mut text_block)
                            && voice::needs_sentence_boundary(&spoken)
                        {
                            spoken.push(' ');
                            self.voice_event(d, &mut pieces, "delta", json!({"voice_turn": turn, "text": " "})).await?;
                        }
                    }
                }
                _ = async {
                    match interrupt_at {
                        Some(at) => tokio::time::sleep_until(at).await,
                        None => std::future::pending().await,
                    }
                } => {
                    meter.add(&resident.take_usage().tokens);
                    interrupt_at = None;
                    active = None;
                    restart = Some(Duration::ZERO);
                }
                _ = inputs.wait(d.aid, call_id), if input_poll.is_none() && interrupt_at.is_none() => {
                    if d.flags.lost.load(Ordering::SeqCst) || d.flags.stopped.load(Ordering::SeqCst) {
                        meter.add(&resident.take_usage().tokens);
                        return Err(Fail::runtime("Voice session lease ended"));
                    }
                    let phase = if warming || active.is_some() { "busy" } else { "ready" };
                    poll_began = Instant::now();
                    input_poll = Some(Box::pin(self.voice_inputs(d.aid, phase)));
                }
                input = voice::in_flight(&mut input_poll) => {
                    input_poll = None;
                    let input = input?;
                    let poll_ms = u64::try_from(poll_began.elapsed().as_millis()).unwrap_or(u64::MAX);
                    if input.is_null() || input["closed"] == true {
                        meter.add(&resident.take_usage().tokens);
                        return Ok(());
                    }
                    let turn = text_of(&input["turn"]["id"]);
                    if let Some(in_progress) = &active {
                        if *in_progress != turn && interrupt_at.is_none() {
                            // What this answer said so far is written now: nothing more of it is read.
                            pieces.cut_off();
                            let at = tokio::time::Instant::now() + VOICE_INTERRUPT_WAIT;
                            let sent = tokio::time::timeout_at(at, resident.cancel_turn()).await;
                            interrupt_at = Some(match sent {
                                Ok(Ok(())) => at,
                                _ => tokio::time::Instant::now(),
                            });
                        }
                        continue;
                    }
                    if warming || turn.is_empty() || turn == last {
                        continue;
                    }
                    let question = voice_question(&input["turn"], &mut notes_stamp);
                    resident.send_turn(&question).await?;
                    clock = voice::VoiceClock::sent(Some(poll_ms));
                    spoken.clear();
                    model.clear();
                    text_block = false;
                    last.clone_from(&turn);
                    active = Some(turn);
                }
            }
        }
    }

    /// Writes one event of a voice call. Its text goes through `pieces`, one for the whole session.
    pub(crate) async fn voice_event(
        &self,
        d: &Drive<'_>,
        pieces: &mut Pieces<'_>,
        kind: &str,
        payload: Value,
    ) -> Result<(), Fail> {
        let mut rows: Vec<(String, String)> = vec![];
        if kind == "delta" {
            rows.extend(
                pieces
                    .next(payload)
                    .iter()
                    .map(|p| ("delta".into(), p.to_string())),
            );
        } else {
            rows.extend(
                pieces
                    .end(kind == "error")
                    .map(|p| ("delta".into(), p.to_string())),
            );
            let clean = d
                .redactor
                .map_or_else(|| payload.clone(), |r| r.scrub_json(&payload).into_owned());
            rows.push((kind.into(), clean.to_string()));
        }
        if rows.is_empty() {
            return Ok(());
        }
        let aid = d.aid.to_owned();
        self.state.off(move |s| s.append_batch(&aid, &rows)).await?;
        d.wake.notify_one();
        Ok(())
    }

    async fn ack_input(&self, aid: &str, mid: &str) -> Result<(), ApiError> {
        match self
            .client
            .post(
                &format!("attempts/{aid}/inputs/{mid}/ack"),
                &json!({}),
                Some(&format!("input-ack:{aid}:{mid}")),
            )
            .await
        {
            Err(e) if e.status != 404 => Err(e),
            _ => Ok(()),
        }
    }

    /// This attempt's inputs the hub holds for it: what `steer_inputs` takes.
    pub(crate) async fn fetch_inputs(&self, aid: &str) -> Result<Vec<Value>, Fail> {
        let result = self
            .client
            .post(&format!("attempts/{aid}/inputs"), &json!({}), None)
            .await?;
        Ok(result["messages"].as_array().cloned().unwrap_or_default())
    }

    /// Steer inputs `fetch_inputs` read into the running turn, each acknowledged once applied; one the turn refused as
    /// it ended is carried. A host that says which steers it read (Codex) applies one only when it records it: until
    /// then it waits in `steered`, steered once, and `settle_steers` acknowledges or carries it.
    #[allow(clippy::too_many_arguments)]
    pub(crate) async fn steer_inputs(
        &self,
        aid: &str,
        host: &Host,
        thread: &str,
        turn: &str,
        carried: &mut BTreeMap<String, Value>,
        steered: &mut BTreeMap<String, Value>,
        messages: &[Value],
    ) -> Result<(), Fail> {
        for message in messages {
            let mid = text_of(&message["id"]);
            let phase = self.state.input_phase_off(aid, &mid, None).await?;
            if phase.as_deref() == Some("dispatching") {
                return Err(Fail::runtime(
                    "Input delivery is uncertain; stop before dispatching it twice",
                ));
            }
            // Handed over again while the host has not read it yet: it was steered, so it is not sent twice.
            if phase.as_deref() == Some("steered") {
                steered.entry(mid).or_insert_with(|| message.clone());
                continue;
            }
            // Carried once is carried for good: the hub hands it over again until it is acknowledged, and a turn that
            // takes steers by then (a busy-model retry, drive.rs) must not get it before the carried turn does too. An
            // input after a carried one waits behind it, in order.
            if phase.as_deref() == Some("carried")
                || (!carried.is_empty() && phase.as_deref() != Some("applied"))
            {
                if phase.as_deref() != Some("carried") {
                    self.state
                        .input_phase_off(aid, &mid, Some("carried"))
                        .await?;
                }
                carried.insert(mid, message.clone());
                continue;
            }
            if phase.as_deref() != Some("applied") {
                // Kept from before it is sent, so an end that cuts this short (a deadline, a drain) still asks the host
                // whether it was read.
                let records = host.steer_read(&mid).is_some();
                if records {
                    steered.insert(mid.clone(), message.clone());
                }
                self.state
                    .input_phase_off(aid, &mid, Some("dispatching"))
                    .await?;
                match host
                    .steer(thread, turn, &input_text(message, false), &mid)
                    .await
                {
                    Ok(()) => {}
                    Err(HostError::SteerRefused(_)) => {
                        self.state
                            .input_phase_off(aid, &mid, Some("carried"))
                            .await?;
                        steered.remove(&mid);
                        carried.insert(mid, message.clone());
                        continue;
                    }
                    Err(e) => return Err(e.into()),
                }
                if records {
                    self.state
                        .input_phase_off(aid, &mid, Some("steered"))
                        .await?;
                    continue;
                }
                self.state
                    .input_phase_off(aid, &mid, Some("applied"))
                    .await?;
            }
            self.ack_input(aid, &mid).await?;
        }
        self.settle_steers(aid, host, steered, carried, false).await
    }

    /// Acknowledge each input in `steered` the host has since read. Once its turn has ended (`ended`), one still unread
    /// was dropped with it (a Stop, a drain, a deadline): it is carried, so the next turn takes it or the result reports
    /// it undelivered, never acknowledged. Every input is settled before the first refused acknowledgement is returned.
    /// One leaves `steered` only once it is settled: a drain can cancel this at any await, and the turn's end settles
    /// what is left (execute/turn.rs).
    pub(crate) async fn settle_steers(
        &self,
        aid: &str,
        host: &Host,
        steered: &mut BTreeMap<String, Value>,
        carried: &mut BTreeMap<String, Value>,
        ended: bool,
    ) -> Result<(), Fail> {
        let mut refused = None;
        for mid in steered.keys().cloned().collect::<Vec<_>>() {
            if host.steer_read(&mid) != Some(false) {
                self.state
                    .input_phase_off(aid, &mid, Some("applied"))
                    .await?;
                if let Err(e) = self.ack_input(aid, &mid).await {
                    refused.get_or_insert(e);
                }
                steered.remove(&mid);
            } else if ended {
                self.state
                    .input_phase_off(aid, &mid, Some("carried"))
                    .await?;
                if let Some(message) = steered.remove(&mid) {
                    carried.insert(mid, message);
                }
            }
        }
        refused.map_or(Ok(()), |e| Err(e.into()))
    }

    pub(crate) async fn carry_inputs(
        &self,
        aid: &str,
        host: &Host,
        thread: &str,
        carried: &mut BTreeMap<String, Value>,
        effort: Option<&str>,
    ) -> Result<String, Fail> {
        for mid in carried.keys() {
            self.state
                .input_phase_off(aid, mid, Some("dispatching"))
                .await?;
        }
        let text = carried
            .values()
            .map(|m| input_text(m, true))
            .collect::<Vec<_>>()
            .join("\n\n");
        let turn = host.start_turn(thread, &text, effort).await?;
        // The new turn has them now: whatever fails below, they are not reported undelivered and run a second time.
        let taken = std::mem::take(carried);
        for mid in taken.keys() {
            self.state
                .input_phase_off(aid, mid, Some("applied"))
                .await?;
        }
        for mid in taken.keys() {
            // The hub hands an unacknowledged input over again, and `steer_inputs` then acknowledges it by its phase.
            if let Err(e) = self.ack_input(aid, mid).await {
                log(&format!(
                    "Tico runner: follow-up {mid} for {aid} is not acknowledged yet ({})",
                    describe(&e)
                ));
            }
        }
        Ok(turn)
    }
}
