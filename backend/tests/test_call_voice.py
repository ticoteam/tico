"""Voice in Tico Meet calls (docs/meet.md, Voice): speech cut at pauses and stored in the order it was heard, who answers
and when, the bots' spoken replies, End, presence and the bot limit. LiveKit and the Gateway are fakes (FakeMedia, the
meet fixture), and every name is synthetic (Acme, acme.example)."""

import asyncio
import io
import json
import logging
import subprocess
import sys
import threading
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from backend import events, providers, threads
from backend.modules.channels.calls import call_media, call_sessions, call_voice, calls, live_meetings
from backend import bot_settings as BS
from backend.agent_subscriptions import CAPABILITY as PAYER_CAPABILITY
from backend.run_diagnostics import RESTART_TEXT
from backend.store import H, encode
from backend.tests.helpers.api import assign, get, headers, post, put, ready, runner
from backend.tests.helpers.call_media import CONFIG, fake_rtc, wait_until  # noqa: F401 - pytest discovers the RTC fixture
from backend.tests.helpers.calls import (
    PCM_EIGHT_SECONDS,
    PCM_ONE_SECOND,
    SILENCE_ONE_SECOND,
    SYNTHETIC_SPEECH,
    join,
    meet,  # noqa: F401
    speech_response,
    start_call,
    thread,
    thread_texts,
)
from backend.tests.helpers.events import listening, topic
from backend.tests.helpers.live_meetings import live  # noqa: F401
from backend.tests.helpers.new_bot_flows import create_bot
from backend.tests.helpers.credentials import setup as credential_setup
from backend.tests.helpers.company import company_store
from backend.tests.helpers.model_subscriptions import TOKEN, add, codex_file, company, give, machine, on, pick
from backend.tests.helpers.models_preset import connected, on_tico
from scripts import check_wire_contract

SPEECH = array("h", [3000, -3000] * 160).tobytes()  # 20 ms of speech at 16 kHz
QUIET = bytes(640)  # 20 ms of silence
VOICE_CAPS = ("model_subscriptions_v1", PAYER_CAPABILITY, "private_lanes_v1")
RESIDENT_CAPS = (*VOICE_CAPS, "voice_sessions_v1")


def ms(n, frame):
    return frame * (n // 20)


# --- pause detection


def test_speech_is_cut_where_the_speaker_pauses_with_a_little_before_and_after():
    cut = call_voice.Segmenter()
    audio = ms(400, QUIET) + ms(1000, SPEECH) + ms(800, QUIET)
    clips = []
    for at in range(0, len(audio), 1000):  # pieces that do not line up with frames
        clips += cut.feed(audio[at : at + 1000], 5000 + at // call_voice.BYTES_PER_MS)
    [(start, pcm)] = clips
    assert start == 5000 + 400 - call_voice.PREROLL_MS  # the soft start before the first loud frame is kept
    assert len(pcm) // call_voice.BYTES_PER_MS == call_voice.PREROLL_MS + 1000 + call_voice.PREROLL_MS
    assert not cut.speaking and cut.flush() is None


def test_voice_stream_waits_for_a_sentence_boundary_across_deltas():
    timing = {}
    stream = call_voice.ReplyStream(timing)
    stream.add("It costs 3.", 1)
    assert stream.buffer == [] and "sentence" not in timing
    stream.add("14 dollars.", 2)
    assert stream.buffer == [] and "sentence" not in timing
    stream.finish("It costs 3.14 dollars.", 3)
    assert stream.buffer == ["It costs 3.14 dollars."] and timing["sentence"] == 3


def test_voice_stream_plays_the_final_suffix_after_a_trimmed_prefix():
    stream = call_voice.ReplyStream({})
    stream.add(" Yes. ", 1)
    assert stream.buffer == ["Yes."]
    stream.finish("Yes. Tomorrow.", 2)
    assert stream.buffer == ["Yes.", "Tomorrow."]

    cut = call_voice.Segmenter()
    cut.feed(ms(600, SPEECH), 0)
    assert cut.speaking
    start, pcm = cut.flush()  # the speaker stopped sending (muted, left) or the call is ending
    assert start == 0 and len(pcm) == len(ms(600, SPEECH))


def test_a_reply_says_each_sentence_once_even_when_the_model_restates_it():
    # A model that answers, reads something, then gives its answer again: the second saying is never heard.
    stream = call_voice.ReplyStream({})
    stream.add("Rental Meta ads haven't started yet. ", 1)
    stream.add("Rental meta ads haven't started yet! They start Monday. ", 2)
    stream.finish("Rental Meta ads haven't started yet. They start Monday.", 3)
    assert stream.buffer == ["Rental Meta ads haven't started yet.", "They start Monday."]
    assert call_voice.sentences("The review is Friday at noon. The review is Friday at noon.") == [
        "The review is Friday at noon."
    ]


def test_echo_is_nearly_the_words_just_said_and_a_short_answer_never_is():
    said = ["Rental Meta ads haven't started yet.", "They start Monday."]
    assert call_voice.echoes("rental meta ads haven't started yet", said)
    assert call_voice.echoes("they start monday", said)
    assert not call_voice.echoes("why haven't the rental ads started", said)
    assert not call_voice.echoes("yes", said) and not call_voice.echoes("start monday", said)


def test_speech_takes_the_floor_after_300_ms_and_a_cough_does_not():
    cut = call_voice.Segmenter()
    cut.feed(ms(200, SPEECH) + ms(800, QUIET), 0)  # a cough: not enough to stop a bot
    assert cut.barges == 0
    cut.feed(ms(280, SPEECH), 1000)
    assert cut.barges == 0
    cut.feed(ms(20, SPEECH), 1280)  # 300 ms of speech: the floor is theirs, once per utterance
    cut.feed(ms(400, SPEECH), 1300)
    assert cut.barges == 1


def test_a_call_prompt_answers_and_waits_to_be_asked_before_doing_anything():
    prompt = call_voice.SPOKEN_PROMPT.format(call_id="call-1")
    assert "Start no work on your own" in prompt and "wait for their yes" in prompt
    assert "say each thing once" in prompt
    assert 'tico call follow-up --call call-1 "' in prompt


def test_a_long_utterance_is_cut_at_a_minute_and_a_click_is_not_speech():
    cut = call_voice.Segmenter()
    second = ms(1000, SPEECH)
    clips = []
    for n in range(61):
        clips += cut.feed(second, n * 1000)
    assert [len(pcm) // call_voice.BYTES_PER_MS for _start, pcm in clips] == [call_voice.QUESTION_MAX_MS]
    assert cut.speaking  # the last second goes on as the next utterance

    click = call_voice.Segmenter()
    assert click.feed(ms(100, SPEECH) + ms(800, QUIET), 0) == []


def test_a_full_utterance_ends_at_460_ms_but_a_short_fragment_can_continue():
    cut = call_voice.Segmenter()
    first = ms(400, SPEECH) + ms(500, QUIET)
    assert cut.feed(first, 0) == []
    assert cut.feed(ms(600, SPEECH) + ms(440, QUIET), 900) == []
    assert cut.feed(QUIET, 1940) == [(0, first + ms(600, SPEECH) + ms(200, QUIET))]

    short = call_voice.Segmenter()
    assert short.feed(ms(300, SPEECH) + ms(680, QUIET), 0) == []
    assert short.feed(QUIET, 980) == [(0, ms(300, SPEECH) + ms(200, QUIET))]


@pytest.mark.parametrize("speech_ms", [1000, 300])  # a full utterance (450 ms pause) and a short fragment (700 ms)
def test_the_early_snapshot_at_200_ms_of_pause_is_the_clip_the_pause_cuts(speech_ms):
    cut = call_voice.Segmenter()
    assert cut.feed(ms(100, QUIET) + ms(speech_ms, SPEECH) + ms(180, QUIET), 0) == [] and cut.early is None
    assert cut.feed(QUIET, 100 + speech_ms + 180) == []
    snapshot = cut.early
    assert snapshot == (0, ms(100, QUIET) + ms(speech_ms, SPEECH) + ms(200, QUIET))
    pause = call_voice.SILENCE_MS if speech_ms >= call_voice.FRAGMENT_SPEECH_MS else call_voice.FRAGMENT_SILENCE_MS
    clips = []
    for at in range(100 + speech_ms + 200, 100 + speech_ms + pause, 20):
        assert cut.early is snapshot
        clips += cut.feed(QUIET, at)
    assert clips == [snapshot] and cut.early is None


def test_speech_resuming_after_the_early_snapshot_drops_it():
    cut = call_voice.Segmenter()
    cut.feed(ms(1000, SPEECH) + ms(200, QUIET), 0)
    snapshot = cut.early
    assert snapshot is not None
    cut.feed(SPEECH, 1200)
    assert cut.early is None
    [clip] = cut.feed(ms(460, QUIET), 1220)
    assert clip != snapshot and clip[1].startswith(snapshot[1])
    assert cut.feed(ms(100, SPEECH) + ms(200, QUIET), 3000) == [] and cut.early is None  # a click: too little to send


def test_a_reply_is_spoken_without_its_markdown_and_only_its_first_part():
    said = call_voice.spoken("## Plan\n- **Ship** the [review](https://acme.example/r) today.\n```\ncode\n```\nThanks!")
    assert said == "Plan Ship the review today. Thanks!"
    long = " ".join(f"Sentence number {n} is here." for n in range(60))
    cut = call_voice.spoken(long)
    assert len(cut) <= call_voice.SPOKEN_CHARS and cut.endswith(".")
    assert call_voice.sentences("Yes. The rollout needs a review first. Ok.") == [
        "Yes. The rollout needs a review first. Ok."
    ]
    assert call_voice.sentences("The rollout needs a review first. Then Ops can ship it on Friday.") == [
        "The rollout needs a review first.",
        "Then Ops can ship it on Friday.",
    ]


# --- order


def test_clips_are_stored_in_the_order_they_were_heard_whichever_is_transcribed_first(meet, monkeypatch):
    first_in, release = threading.Event(), threading.Event()
    words = iter(["First words", "Second words"])
    lock = threading.Lock()

    def transcribe(base, key, audio, **kw):
        with lock:
            text = next(words)
        if text == "First words":
            first_in.set()
            assert release.wait(10)
        return text

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    call = start_call(meet, thread(meet), speak_replies=False)
    machine = meet.app.state.calls
    machine.ingest(call["id"], "human:ana", PCM_EIGHT_SECONDS, 0)
    assert first_in.wait(10)
    machine.ingest(call["id"], "human:ben", PCM_EIGHT_SECONDS, 1000)  # a later clip, transcribed first
    machine.workers.submit(lambda: None).result(5)
    release.set()
    assert machine.settle()
    assert [r["text"] for r in _chunks(meet, call["meeting_id"])] == ["First words", "Second words"]


# --- who answers, and the answer spoken


def test_in_a_one_to_one_call_the_bot_answers_every_question_aloud_one_at_a_time(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media, voice = call["id"], meet.app.state.call_media, meet.app.state.calls.voice
    heard = []

    def say(call_id, pcm, rate, started=None, mark=None):
        with meet.app.state.store.read() as c:  # the reply committed before any speech was made or played
            heard.append(c.execute("SELECT COUNT(*) FROM live_meeting_chat WHERE role='bot'").fetchone()[0])
        started()
        media.said.append((call_id, pcm, rate))
        return 100

    monkeypatch.setattr(media, "say", say)
    _speak(meet, call_id, 0)
    assert _states(meet, call_id) == [("ops", "thinking", None)]
    _speak(meet, call_id, 10_000)  # asked again while Ops answers: it waits
    assert len(_turns(meet, call["meeting_id"])) == 1

    machine = _machine(meet, "ops")
    _answer(meet, machine, "ops", "**Yes.** Ops can take the reliability review this week.")
    assert "**Yes.** Ops can take the reliability review this week." in thread_texts(meet, cid)
    assert heard == [1] and len(media.said) == 1 and media.said[0][2] == 48000
    assert _states(meet, call_id) == [("ops", "listening", None)]
    with meet.app.state.store.read() as c:
        assert c.execute("SELECT voice_ms FROM calls WHERE id=?", (call_id,)).fetchone()[0] == 100
        reply_id = c.execute("SELECT id FROM live_meeting_chat WHERE role='bot'").fetchone()[0]
    voice.reply(call_id, "ops", reply_id, "Again")  # a reply is spoken once
    meet.app.state.calls.settle()
    assert len(media.said) == 1

    voice.tick()  # the question that waited is asked now
    assert len(_turns(meet, call["meeting_id"])) == 2 and _states(meet, call_id) == [("ops", "thinking", None)]
    media.recorders.pop(call_id)  # another process holds the call now: this one does not play into it
    _answer(meet, machine, "ops", "Done.")
    assert "Done." in thread_texts(meet, cid) and len(media.said) == 1
    assert _states(meet, call_id) == [("ops", "listening", None)]


def test_a_one_to_one_call_can_answer_a_queued_question_using_its_computer_binding(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    _speak(meet, call["id"], 0)
    [turn] = _turns(meet, call["meeting_id"])
    worker = _machine(meet, "ops", resident=True, legacy=True)
    attempt = _claim(meet, worker, "ops")
    assert attempt["message"]["refs"]["live_meeting"]["turn_id"] == turn["id"]
    [sent] = get(meet, "credential-runtime", attempt["token"])["subscriptions"]
    assert sent["value"] == TOKEN and attempt["subscriptions"][0]["source"] == "computer"
    reply = "I can take the reliability review."
    _complete(meet, worker, attempt, reply)
    assert reply in thread_texts(meet, cid)
    assert [played[0] for played in meet.app.state.call_media.said] == [call["id"]]


def test_a_one_to_one_call_wakes_the_runner_and_claims_while_its_bot_is_steering_a_task(meet):
    from backend import events
    from backend.tests.helpers.task_lanes import RUNNER_CAPABILITIES, new_task, task_bot

    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    machine = task_bot(meet, lanes=True, capacity=5)
    post(
        meet,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capacity": 5,
            "capabilities": [*RUNNER_CAPABILITIES, PAYER_CAPABILITY],
            "readiness": {
                "schema_version": 1,
                "runtimes": {default["runtime"]: {"installed": True, "authenticated": "missing"}},
                "bots": {"ops": {"runtime": default["runtime"], "ready": True}},
            },
        },
        token=machine["token"],
    )
    pick(meet, "ops", default["runtime"], add(meet)["id"])
    rid, token = machine["runner_id"], machine["token"]
    task = new_task(meet, "Review the launch")
    claim = {"next_run": True, "start_places": True, "busy_bots": [], "busy_lanes": []}
    task_run = post(meet, "jobs/claim", claim, token)["attempt"]
    assert task_run["lane"] == "task:" + task["id"]
    post(meet, f"attempts/{task_run['id']}/started", {"thread_id": "task-session"}, token)
    followup = post(meet, f"tasks/{task['id']}/comments", {"text": "Check the numbers too.", "to": "bot:ops"})[
        "comment"
    ]
    inputs = post(meet, f"attempts/{task_run['id']}/inputs", {}, token)["messages"]
    assert followup["id"] in [m["id"] for m in inputs]

    call = start_call(meet, _dm(meet), bots=["ops"])
    store = meet.app.state.store
    bell = events.runner_bell(store)
    with store.read() as c:
        cursor = events.latest(c)
    _speak(meet, call["id"], 0, "Can we ship today?")
    [turn] = _turns(meet, call["meeting_id"])
    assert (turn["bot"], turn["status"]) == ("ops", "pending")
    with store.read() as c:
        sent, _, reset, _ = events.runner_read(c, rid, "runner:" + rid, cursor)
    assert not reset
    (work_seq,) = [seq for seq, frame in sent if frame["kind"] == "work" and frame["bots"] == ["ops"]]
    assert bell.latest >= work_seq

    claim["busy_lanes"] = ["ops|" + task_run["lane"]]
    call_run = post(meet, "jobs/claim", claim, token)["attempt"]
    assert call_run is not None
    assert call_run["lane"] != task_run["lane"]
    assert call_run["message"]["refs"]["live_meeting"]["meeting_id"] == call["meeting_id"]
    with store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (task_run["id"],)).fetchone()[0] == "running"


def test_a_bot_that_does_not_answer_in_time_is_cut_off_and_its_late_answer_is_never_heard(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    machine = _machine(meet, "ops")
    _speak(meet, call["id"], 0)
    attempt = _claim(meet, machine, "ops")  # the run starts, and is slow
    now[0] += call_voice.ANSWER_SECONDS - 1
    voice.tick()
    assert _turns(meet, call["meeting_id"])[0]["status"] in ("pending", "claimed")
    now[0] += 2
    voice.tick()
    [turn] = _turns(meet, call["meeting_id"])
    assert (turn["status"], turn["skip_reason"]) == ("skipped", "voice_deadline")
    shown = get(meet, f"calls/{call['id']}")["voice"]
    assert shown["note"].endswith("couldn't answer in time") and shown["bots"][0]["state"] == "listening"
    _complete(meet, machine, attempt, "A late answer.")
    assert "A late answer." not in thread_texts(meet, cid) and meet.app.state.call_media.said == []


def test_in_a_group_call_only_a_named_bot_answers_and_a_question_left_waiting_too_long_is_dropped(meet):
    cid = thread(meet)
    call = start_call(meet, cid, bots=["ops", "finance"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    _speak(meet, call["id"], 0, "The rollout needs a review")
    assert _turns(meet, call["meeting_id"]) == []  # nobody named, and the router's windows do not run in a voice call
    assert live_meetings._run_windows(meet.app, call["meeting_id"]) is None
    _speak(meet, call["id"], 10_000, "Ops, can you take the review?")
    _speak(meet, call["id"], 20_000, "Finance, what does it cost?")
    assert [t["bot"] for t in _turns(meet, call["meeting_id"])] == ["ops"]
    assert dict((s, st) for s, st, _c in _states(meet, call["id"])) == {"ops": "thinking", "finance": "waiting"}
    now[0] += call_voice.ANSWER_SECONDS + 1
    voice.tick()  # Ops ran out of time, and Finance's question has waited too long
    assert [t["bot"] for t in _turns(meet, call["meeting_id"])] == ["ops"]
    shown = get(meet, f"calls/{call['id']}")["voice"]
    assert {b["state"] for b in shown["bots"]} == {"listening"} and shown["note"].endswith("missed a question")


def test_a_clip_that_cannot_be_transcribed_asks_for_a_repeat_and_asks_no_bot(meet, monkeypatch):
    def refuse(base, key, audio, **kw):
        raise call_media.MediaUnavailable("The Gateway's speech-to-text answered 503", 503)

    monkeypatch.setattr(call_media, "transcribe", refuse)
    call = start_call(meet, _dm(meet), bots=["ops"])
    _speak(meet, call["id"], 0)
    assert _turns(meet, call["meeting_id"]) == [] and _chunks(meet, call["meeting_id"]) == []
    assert get(meet, f"calls/{call['id']}")["voice"]["note"] == calls.REPEAT_NOTE


def test_a_voice_that_fails_leaves_the_reply_as_text_and_logs_why(meet, monkeypatch, caplog):
    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(404)))
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    _speak(meet, call["id"], 0)
    with caplog.at_level(logging.WARNING, logger="tico.call_voice"):
        _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []
    assert any("call_voice_speech_failed" in r.getMessage() and "status=404" in r.getMessage() for r in caplog.records)
    assert _states(meet, call["id"]) == [("ops", "listening", None)]


def test_each_voice_turn_logs_one_timing_line_with_no_words_in_it(meet, monkeypatch, caplog):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    machine = _machine(meet, "ops")

    def synthesize(request):
        now[0] += 0.33
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(synthesize))

    def lines():
        found = [r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_turn ")]
        return [dict(part.split("=", 1) for part in line.split()[1:]) for line in found]

    with caplog.at_level(logging.WARNING, logger="tico.call_voice"):
        _speak(meet, call["id"], 0)
        _answer(meet, machine, "ops", "Ops can take the reliability review.")
        _speak(meet, call["id"], 10_000)  # the next one is not answered in time
        _claim(meet, machine, "ops")
        now[0] += call_voice.ANSWER_SECONDS + 1
        voice.tick()
    spoken, skipped = lines()
    fields = {
        "call_id",
        "bot",
        "turn",
        "outcome",
        "skip_reason",
        "transcribe_ms",
        "queue_ms",
        "answer_ms",
        "speech_ms",
        "heard_to_transcript_ms",
        "tts_first_chunk_ms",
        "total_ms",
        "first_token_ms",
        "first_sentence_ms",
        "first_audio_ms",
        "first_audio_p90_ms",
    }
    assert set(spoken) == set(skipped) == fields
    # A skipped turn adds nothing to the p90: it is the one spoken turn's.
    assert spoken["first_audio_p90_ms"] == skipped["first_audio_p90_ms"] == spoken["first_audio_ms"]
    assert (spoken["call_id"], spoken["bot"], spoken["outcome"], spoken["skip_reason"]) == (
        call["id"],
        "ops",
        "spoken",
        "null",
    )
    assert all(spoken[k].isdigit() for k in ("transcribe_ms", "queue_ms", "answer_ms", "speech_ms", "total_ms"))
    assert spoken["heard_to_transcript_ms"] == spoken["transcribe_ms"]
    assert spoken["tts_first_chunk_ms"] == "330" and skipped["tts_first_chunk_ms"] == "null"
    assert (skipped["outcome"], skipped["skip_reason"]) == ("skipped", "voice_deadline")
    assert (
        skipped["queue_ms"].isdigit() and skipped["answer_ms"] == skipped["speech_ms"] == skipped["total_ms"] == "null"
    )
    assert not any(
        "reliability" in r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_turn")
    )


@pytest.mark.parametrize("legacy", [False, True], ids=["per-attempt-payer", "computer-binding"])
def test_call_warms_one_subscription_run_and_speaks_before_the_final_reply(meet, monkeypatch, caplog, legacy):
    worker = _machine(meet, "ops", resident=True, signed_in=False, legacy=legacy)
    token = worker["token"]
    cid = _dm(meet)
    call = start_call(meet, cid)
    post(meet, f"calls/{call['id']}/bots", {"bots": ["ops"]})
    attempt = _claim(meet, worker, "ops")
    path = f"attempts/{attempt['id']}"
    assert attempt["config"]["model"] == "claude-sonnet-5-5"
    assert len(attempt["subscriptions"]) == 1 and attempt["gateway"] is False
    if legacy:
        [sent] = get(meet, "credential-runtime", attempt["token"])["subscriptions"]
        assert sent["value"] == TOKEN and attempt["subscriptions"][0]["source"] == "computer"
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"] == {"closed": False}
    heard = threading.Event()
    media = meet.app.state.call_media

    def record(call_id, frames, mark, budget, before, started):
        async def play():
            previous, played = None, 0
            async with aclosing(frames):
                async for index, frame in frames:
                    if index != previous and before(index):
                        previous = index
                        played += media.say(call_id, frame, call_media.VOICE_RATE, lambda: started(index), mark)
                        heard.set()
            return played, False

        return asyncio.run(play())

    monkeypatch.setattr(media, "say_stream", record)
    _speak(meet, call["id"], 0)
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == SYNTHETIC_SPEECH
    prep = post(meet, "jobs/claim", {"bot": "ops"}, token)["attempt"]
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    first, full = "Yes.", "Yes. Ops can take the reliability review."
    caplog.set_level(logging.INFO, logger="tico.calls")
    with caplog.at_level(logging.INFO, logger="tico.call_voice"):
        post(
            meet,
            f"{path}/events",
            {
                "events": [
                    {"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Yes"}},
                    {"seq": 2, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": ". "}},
                ]
            },
            token,
        )
        assert heard.wait(10), "the first sentence never played before Claude finished"
        assert full not in thread_texts(meet, cid)
        post(
            meet,
            f"{path}/events",
            {
                "events": [
                    {
                        "seq": 3,
                        "kind": "message",
                        "payload": {
                            "voice_turn": turn["id"],
                            "text": full,
                            "final": True,
                            "timing": {"poll_ms": 41, "first_frame_ms": 380, "first_text_ms": None},
                        },
                    },
                ]
            },
            token,
        )
        assert meet.app.state.calls.settle()
    assert full in thread_texts(meet, cid)
    assert len(media.said) == 2
    assert first not in thread_texts(meet, cid)
    runner = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_runner "))
    assert runner.endswith(f"turn={turn['id']} poll_ms=41 first_frame_ms=380 first_text_ms=null")
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_turn "))
    timing = dict(piece.split("=", 1) for piece in line.split()[1:])
    assert 0 <= int(timing["first_token_ms"]) <= int(timing["first_sentence_ms"]) <= int(timing["first_audio_ms"])
    assert timing["first_audio_p90_ms"] == timing["first_audio_ms"]  # the one spoken turn so far
    bundle = json.loads(get(meet, "support/diagnostics")["text"])
    record = [line for line in bundle["logs"]["server"] if "call_voice_turn " in line][-1]
    for field in ("first_token_ms", "first_sentence_ms", "first_audio_ms", "first_audio_p90_ms"):
        assert f"{field}={timing[field]} " in record
    with meet.app.state.store.read() as c:
        assert (
            c.execute("SELECT ran_model FROM live_meeting_turns WHERE id=?", (turn["id"],)).fetchone()[0]
            == "claude-sonnet-5-5"
        )

    _speak(meet, call["id"], 10_000)
    another = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert another["id"] != turn["id"]
    post(meet, f"calls/{call['id']}/end", {})
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"] == {"closed": True}
    post(
        meet,
        f"{path}/events",
        {
            "events": [
                {"seq": 4, "kind": "delta", "payload": {"voice_turn": another["id"], "text": "Too late."}},
            ]
        },
        token,
    )
    assert len(media.said) == 2 and "Too late." not in thread_texts(meet, cid)


def test_first_audio_p90_is_the_nearest_rank_over_the_latest_spoken_turns():
    voice = call_voice.Voice(None, None, None)
    assert voice._p90(None) is None
    assert [voice._p90(ms) for ms in range(100, 1100, 100)][-1] == 900  # ten spoken turns: the ninth
    assert voice._p90(None) == 900  # a turn that was never spoken counts for nothing
    for _ in range(call_voice.FIRST_AUDIO_WINDOW):
        voice._p90(50)
    assert voice._p90(None) == 50  # only the latest FIRST_AUDIO_WINDOW turns


@pytest.mark.parametrize("resident", [True, False], ids=["resident", "legacy"])
def test_voice_uses_the_bots_model_with_medium_effort_and_concise_output(meet, resident):
    credential_setup(meet)
    company(meet)
    model = "claude-sonnet-5-5"
    on(meet, "ops", "claude", model)
    with meet.app.state.store.transaction() as c:
        BS.update(c, "ops", {"reasoning_effort": "high", "output_style": "Explanatory"})
    settings = get(meet, "providers")
    put(
        meet,
        "providers",
        {
            "enabled": settings["enabled"],
            "meeting_model": "claude-haiku-5-5",
            "expected_revision": settings["revision"],
        },
    )
    worker = machine(meet, caps=RESIDENT_CAPS if resident else VOICE_CAPS)
    pick(meet, "ops", "claude", add(meet)["id"])
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"], model="claude-opus-5-5", effort="medium")
    assert call["effort"] == "medium"  # what the call shows is what its turns run at
    if not resident:
        _speak(meet, call["id"], 0)
    attempt = _claim(meet, worker, "ops")
    keys = ("model", "reasoning_effort", "output_style")
    assert [attempt["config"][key] for key in keys] == [model, "medium", "Concise"]

    prep = _claim(meet, worker, "ops")
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    _complete(meet, worker, prep, "Prepared for the call.")
    followup = post(
        meet,
        "tasks",
        {"owner": "ops", "title": "Check the review schedule", "body": "Follow up from the call."},
        token=attempt["token"],
    )
    post(
        meet,
        f"tasks/{followup['id']}/comments",
        {"text": "Please check the schedule.", "needs_action": True, "to": "bot:ops"},
    )
    task = _claim(meet, worker, "ops")
    assert task["task"]["id"] == followup["id"]
    assert [task["config"][key] for key in keys] == [model, "high", "Explanatory"]


@pytest.mark.parametrize("recovered", ["reported", "expired"])
def test_codex_call_recovers_the_resident_job_without_replaying_its_question(meet, recovered):
    credential_setup(meet)
    company(meet)
    model = providers.recommended("openai")["id"]
    on(meet, "ops", "codex", model)
    caps = (*RESIDENT_CAPS, "voice_session_resume_v1")
    assert not call_sessions.accepts_runner(call_sessions.model_spec(model), list(caps[:-1]))
    worker = machine(meet, caps=caps)
    pick(meet, "ops", "codex", add(meet, kind="codex_login", secret=codex_file())["id"])
    token = worker["token"]
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    assert attempt["message"]["refs"]["live_meeting"]["voice_call"] == call["id"]
    assert (attempt["config"]["model"], attempt["config"]["reasoning_effort"]) == (model, "medium")
    _complete(meet, worker, _claim(meet, worker, "ops"), "Prepared for the call.")
    _speak(meet, call["id"], 0)
    path = f"attempts/{attempt['id']}"
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    if recovered == "reported":
        post(meet, f"{path}/complete", {"outcome": "interrupted", "text": RESTART_TEXT, "last_seq": 0}, token)
    else:
        with meet.app.state.store.transaction() as c:
            c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-1), attempt["id"]))
            meet.app.state.execution.expire(c, attempt_ids=[attempt["id"]])
    assert _turns(meet, call["meeting_id"])[0]["status"] == "skipped"
    restarted = _claim(meet, worker, "ops")
    assert restarted["id"] != attempt["id"] and restarted["message"]["id"] == attempt["message"]["id"]
    resumed = post(meet, f"attempts/{restarted['id']}/inputs", {}, token)["call_voice"]
    assert resumed == {"closed": False}
    meet.app.state.calls.voice.tick()
    _speak(meet, call["id"], 3500, text="Ops, when should we meet next?")
    another = post(meet, f"attempts/{restarted['id']}/inputs", {}, token)["call_voice"]["turn"]
    assert another["id"] != turn["id"]


def test_call_end_stops_a_leased_resident_before_it_can_start(meet):
    worker = _machine(meet, "ops", resident=True)
    token = worker["token"]
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = post(meet, "jobs/claim", {"bot": "ops", "start_places": True}, token)["attempt"]
    path = f"attempts/{attempt['id']}"
    post(meet, f"{path}/start-place", {"waiting": "shared login"}, token)
    post(meet, f"calls/{call['id']}/end", {})
    renewed = post(meet, f"{path}/renew", {}, token)
    assert renewed["stop"] is True and renewed["lease_until"] == attempt["lease_until"]
    assert post(meet, f"{path}/start-place", {}, token) == {"reserved": False, "stop": True}
    post(meet, f"{path}/started", {"thread_id": "must-not-start"}, token, expected=409)
    assert post(meet, f"{path}/complete", {"outcome": "interrupted", "last_seq": 0}, token)["outcome"] == "interrupted"
    with meet.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE attempt_id=?", (attempt["id"],)).fetchone()[0] == "canceled"


def test_detached_resident_can_settle_without_saving_late_content(meet):
    worker = _machine(meet, "ops", resident=True)
    token = worker["token"]
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    path = f"attempts/{attempt['id']}"
    response = meet.request("DELETE", f"/api/v2/calls/{call['id']}/bots/ops", json={}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    assert post(meet, f"{path}/inputs", {}, token) == {"messages": [], "call_voice": {"closed": True}}
    assert (
        post(
            meet,
            f"{path}/events",
            {"events": [{"seq": 1, "kind": "delta", "payload": {"text": "Detached text"}}]},
            token,
        )["ack_seq"]
        == 1
    )
    body = {
        "outcome": "completed",
        "text": "Detached text",
        "last_seq": 1,
        "usage": {"input_tokens": 100, "output_tokens": 10, "model": "Detached text"},
    }
    other = runner(meet, label="Other Mac")
    post(meet, f"{path}/complete", body, other["token"], expected=403)
    result = post(meet, f"{path}/complete", body, token, key="finished-after-detach")
    assert result == {"attempt_id": attempt["id"], "outcome": "interrupted", "message": None}
    assert post(meet, f"{path}/complete", body, token, key="finished-after-detach") == result
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT state,final_text,last_seq,input_tokens,output_tokens,billing,usage_model FROM attempts WHERE id=?",
            (attempt["id"],),
        ).fetchone()
        assert tuple(row) == ("interrupted", "", 0, 100, 10, "subscription", attempt["config"]["model"])
    assert "Detached text" not in thread_texts(meet, cid)


def test_forged_meeting_refs_on_a_gateway_job_cannot_skip_another_bots_turn(meet, monkeypatch):
    connected(meet, monkeypatch)
    call = start_call(meet, thread(meet), bots=["ops", "finance"])
    _speak(meet, call["id"], 0, "Finance, can you take the review?")
    [victim] = _turns(meet, call["meeting_id"])
    worker = runner(meet)
    assign(meet, worker, "ops")
    on_tico(meet, worker, isolated=True, capabilities=("private_lanes_v1",))
    target = "bot:ops"
    with meet.app.state.store.transaction() as c:
        conv = H.open_conversation(c, "human:ana", [target], kind="chat", subject="Finance")["id"]
        H.say(
            c,
            "human:ana",
            target,
            "Check this",
            conversation_id=conv,
            refs={"live_meeting": {"meeting_id": call["meeting_id"], "turn_id": victim["id"]}},
        )
    attempt = post(meet, "jobs/claim", {"bot": "ops"}, worker["token"])["attempt"]
    assert attempt["gateway"] is True
    assert _turns(meet, call["meeting_id"])[0]["status"] == "pending"


def test_legacy_voice_refuses_api_credentials_and_turns_fallback_off_on_a_plan(meet):
    worker = _machine(meet, "ops", subscription=False)
    token = worker["token"]
    key = add(meet, kind="anthropic_key", secret="sk-ant-api03-" + "a" * 48)["id"]
    pick(meet, "ops", "claude", key, kind="key")
    call = start_call(meet, _dm(meet), bots=["ops"])
    _speak(meet, call["id"], 0)
    prep = post(meet, "jobs/claim", {"bot": "ops"}, token)["attempt"]
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    [turn] = _turns(meet, call["meeting_id"])
    assert (turn["status"], turn["skip_reason"]) == ("skipped", "voice_requires_subscription")
    pick(meet, "ops", "claude", add(meet)["id"])
    meet.app.state.calls.voice.tick()
    _speak(meet, call["id"], 10_000)
    attempt = _claim(meet, worker, "ops")
    assert attempt["config"]["fallback"] == {"off": True} and not attempt["gateway"]
    assert attempt["subscriptions"][0]["billing"] == "subscription"


def test_pending_resident_question_moves_to_legacy_once_when_runner_loses_capability(meet):
    _machine(meet, "ops", resident=True)
    call = start_call(meet, _dm(meet), bots=["ops"])
    _speak(meet, call["id"], 0)
    [turn] = _turns(meet, call["meeting_id"])
    worker = runner(meet, label="Legacy Mac")
    assign(meet, worker, "ops", generation=1)
    post(
        meet,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["model_subscriptions_v1", "private_lanes_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"claude": {"installed": True, "authenticated": "missing"}},
                "bots": {"ops": {"runtime": "claude", "ready": True}},
            },
        },
        token=worker["token"],
    )
    sid = get(meet, "bots/ops/subscriptions")["subscriptions"]["claude"]["subscription_id"]
    give(meet, worker, "claude", sid)  # an older runner can still carry the exact selected plan
    attempt = _claim(meet, worker, "ops")
    assert attempt["message"]["refs"]["live_meeting"]["turn_id"] == turn["id"]
    prep = post(meet, "jobs/claim", {"bot": "ops"}, worker["token"])["attempt"]
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    _complete(meet, worker, attempt, "The review is tomorrow.")
    assert _turns(meet, call["meeting_id"])[0]["status"] == "replied"
    with meet.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM messages WHERE json_extract(refs,'$.live_meeting.turn_id')=?",
                (turn["id"],),
            ).fetchone()[0]
            == 1
        )


def test_resident_primer_and_inputs_read_each_bots_current_notes(meet):
    call = start_call(meet, thread(meet), bots=["ops", "finance"])
    notes = f"calls/{call['id']}/bot-notes"
    initial = "The review starts Monday."
    other = "Private finance notes."
    update = "The review moved to Tuesday."
    post(meet, notes, {"text": initial}, token="ops-live")
    post(meet, notes, {"text": other}, token="finance-live")
    worker = _machine(meet, "ops", resident=True)
    utterance = "Ops, when is the reliability review?"
    _speak(meet, call["id"], 0, utterance)
    attempt = _claim(meet, worker, "ops")
    assert initial in attempt["message"]["body"] and other not in attempt["message"]["body"]
    post(meet, notes, {"text": update}, token="ops-live")
    brief = initial + "\n\n" + update
    path = f"attempts/{attempt['id']}/inputs"
    token = worker["token"]
    assert post(meet, path + "?voice=busy", {}, token)["call_voice"] == {"closed": False}
    recap = post(meet, path + "?voice=restart", {}, token)["call_voice"]["primer"]
    assert brief in recap and other not in recap and utterance in recap
    assert _turns(meet, call["meeting_id"])[0]["status"] == "pending"
    assert post(meet, path, {}, token)["call_voice"]["turn"]["notes"] == brief


def test_voice_inputs_wake_only_the_runner_holding_the_attempt(meet, tmp_path, api_database):
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    other = runner(meet, label="Other computer")
    ready(meet, other, [], capabilities=("voice_inputs_v1",))
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    store, rid = meet.app.state.store, worker["runner_id"]

    def newest(database):
        with database.read() as c:
            return events.latest(c)

    def sent(database, runner_id, after):
        with database.read() as c:
            frames, _, reset, _ = events.runner_read(c, runner_id, "runner:" + runner_id, after)
        assert not reset
        return [data for _, data in frames if data["kind"] == "voice_inputs"]

    second = tmp_path / "second-company"
    second.mkdir()
    second_store = company_store(second, api_database)
    try:
        with second_store.transaction() as c:
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES(?,?,?,?,?)",
                (rid, "Other company's computer", "ana", "synthetic-runner", H.now()),
            )
        start, second_start = newest(store), newest(second_store)
        _speak(meet, call["id"], 0)
        [hint] = sent(store, rid, start)
        assert hint == {
            "seq": hint["seq"],
            "kind": "voice_inputs",
            "bots": [],
            "attempt_id": attempt["id"],
            "call_id": call["id"],
        }
        assert events.runner_bell(store).latest >= hint["seq"]
        assert sent(store, other["runner_id"], start) == sent(second_store, rid, second_start) == []

        start = newest(store)
        # Notes reach the resident with the next utterance: a note on its own wakes nothing.
        with store.transaction() as c:
            c.execute(
                "INSERT INTO changes(topic,kind,subject_id,bot,created_at) VALUES('threads','call.notes',?,?,?)",
                (call["id"], "ops", H.now()),
            )
        assert sent(store, rid, start) == []

        # A hint written while this computer held the attempt is not sent once the bot has moved away.
        with store.transaction() as c:
            events.queue_voice_inputs(c, store, call["id"], "ops")
        assert len(sent(store, rid, start)) == 1
        with store.transaction() as c:
            c.execute(
                "UPDATE assignments SET runner_id=?,generation=generation+1 WHERE bot='ops'", (other["runner_id"],)
            )
        with store.read() as c:
            frames, cursor, reset, more = events.runner_read(c, rid, "runner:" + rid, start)
        assert (reset, more) == (False, False)
        assert [data for _, data in frames if data["kind"] == "voice_inputs"] == []
        assert cursor == newest(store)  # past the skipped hint
    finally:
        second_store.close()


def test_the_runner_stream_names_the_attempt_and_call_a_voice_hint_wakes(meet, monkeypatch):
    """The hint as the computer's stream sends it: the runner wire keeps `attempt_id` (backend/runs.py RUNNER_WIRE),
    the field the resident session matches it on (runner-rs/src/events.rs VoiceInputs). Renamed `run_id` like a public
    answer, it matched nothing and every turn waited for the session's 3 s backstop read (0.6.81)."""
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    monkeypatch.setattr(events, "KEEPALIVE_SECONDS", 0.5)  # the server notices the closed stream and stops
    # The doorbell alone wakes the stream: its shared look for other processes' writes never comes in this test.
    monkeypatch.setattr(events.runner_bell(meet.app.state.store), "_every", 3600)
    with listening(meet.app) as open_stream:
        stream = open_stream(worker["token"], path="/api/v2/runners/me/events")
        stream.until(topic("ready"))
        _speak(meet, call["id"], 0)
        hint = stream.until(topic("runner", kind="voice_inputs"), timeout=10)["data"]
    assert hint == {
        "seq": hint["seq"],
        "kind": "voice_inputs",
        "bots": [],
        "attempt_id": attempt["id"],
        "call_id": call["id"],
    }
    contract = check_wire_contract.load()["wire"]
    assert check_wire_contract.errors(hint, {"$ref": "#/$defs/RunnerFrame"}, contract) == []


def test_a_warm_reply_that_stalls_mid_sentence_is_cut_off_at_its_deadline(meet, caplog):
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    path, token = f"attempts/{attempt['id']}", worker["token"]
    _speak(meet, call["id"], 0)
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    post(
        meet,
        f"{path}/events",
        {"events": [{"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "I think"}}]},
        token,
    )
    store, rid = meet.app.state.store, worker["runner_id"]
    with store.read() as c:
        start = events.latest(c)
    now[0] += call_voice.ANSWER_SECONDS + 1
    voice.tick()
    # The resident is woken to drop the expired answer at once.
    with store.read() as c:
        frames = events.runner_read(c, rid, "runner:" + rid, start)[0]
    assert [data["attempt_id"] for _, data in frames if data["kind"] == "voice_inputs"] == [attempt["id"]]
    assert voice.settle(5), "the expired speech stream is still holding a player"
    [expired] = _turns(meet, call["meeting_id"])
    assert (expired["status"], expired["skip_reason"]) == ("skipped", "voice_deadline")
    assert meet.app.state.call_media.said == []
    [line] = [record.message for record in caplog.records if record.message.startswith("call_voice_turn ")]
    assert "skip_reason=voice_deadline " in line
    _speak(meet, call["id"], 10_000)
    next_turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert next_turn["id"] != turn["id"]


def _warm(meet):
    """A 1:1 call with Ops on a resident session that has claimed the first question."""
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    path, token = f"attempts/{attempt['id']}", worker["token"]
    _speak(meet, call["id"], 0)
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    return call, worker, attempt, path, token, turn


def test_speaking_over_a_bot_stops_its_voice_at_once_and_what_they_say_is_asked_next(meet):
    call, worker, attempt, path, token, turn = _warm(meet)
    call_id, media, voice = call["id"], meet.app.state.call_media, meet.app.state.calls.voice
    post(
        meet,
        f"{path}/events",
        {
            "events": [
                {"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Well, the long answer"}}
            ]
        },
        token,
    )
    assert _states(meet, call_id)[0][1] == "making_voice"
    store, rid = meet.app.state.store, worker["runner_id"]
    with store.read() as c:
        start = events.latest(c)
    calls_ = meet.app.state.calls
    calls_.ingest(call_id, "human:ana", ms(200, SPEECH), 5_000)  # not yet: a cough is not a barge-in
    assert media.hushed == []
    calls_.ingest(call_id, "human:ana", ms(200, SPEECH), 5_200)  # 400 ms: the person has the floor
    assert media.hushed == [call_id]
    wait_until(lambda: _turns(meet, call["meeting_id"])[0]["status"] == "skipped")
    [cut] = _turns(meet, call["meeting_id"])
    assert cut["skip_reason"] == "interrupted"
    assert _states(meet, call_id) == [("ops", "listening", None)]
    with store.read() as c:  # the resident is woken to drop the rest of its answer
        frames = events.runner_read(c, rid, "runner:" + rid, start)[0]
    assert [data["attempt_id"] for _, data in frames if data["kind"] == "voice_inputs"] == [attempt["id"]]
    post(  # what it writes after being cut off is never heard
        meet,
        f"{path}/events",
        {"events": [{"seq": 2, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": " goes on. "}}]},
        token,
    )
    assert voice.settle(5) and media.said == []
    # The pause after their words: asked at once, with nothing open before it.
    calls_.ingest(call_id, "human:ana", SILENCE_ONE_SECOND, 5_400)
    assert calls_.settle()
    turns = _turns(meet, call["meeting_id"])
    assert len(turns) == 2 and turns[1]["status"] == "pending"
    assert _states(meet, call_id) == [("ops", "thinking", None)]


def test_a_bot_still_thinking_is_not_cut_off_by_more_speech(meet):
    call, _worker, _attempt, _path, _token, _turn = _warm(meet)
    meet.app.state.calls.ingest(call["id"], "human:ana", ms(600, SPEECH), 5_000)
    assert meet.app.state.call_media.hushed == []
    assert _turns(meet, call["meeting_id"])[0]["status"] == "claimed"


def test_the_bots_own_voice_heard_back_is_never_asked(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    _speak(meet, call_id, 0)
    words = "Rental Meta ads haven't started yet. They start on Monday."
    _answer(meet, _machine(meet, "ops"), "ops", words)
    assert len(media.said) == 1
    _speak(meet, call_id, 10_000, text="Rental Meta ads haven't started yet")  # the phone's speaker, heard back
    assert len(_turns(meet, call["meeting_id"])) == 1
    _speak(meet, call_id, 20_000, text="Why haven't the rental ads started")
    assert len(_turns(meet, call["meeting_id"])) == 2


def test_speech_made_after_the_call_began_ending_is_never_played(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])

    def speech(request):
        with meet.app.state.store.transaction() as c:  # End was pressed while the speech was being made
            c.execute("UPDATE calls SET ending_at=? WHERE id=?", (H.now(), call["id"]))
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(speech))
    _speak(meet, call["id"], 0)
    _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []


def test_a_bot_named_by_its_slug_joins_by_its_id_and_answers_everything_in_its_dm(meet):
    """Call now names bots by slug (the roster's `bot:<slug>`): a bot made through the API has a UUIDv7 id, and the call
    holds that id, so the DM's 1:1 rule finds it. Adding it again by either name is no second bot; it leaves by its
    slug; a name that is no bot is 404."""
    bot = create_bot(meet, "field-helper")
    assert bot != "field-helper"
    dm = get(meet, "threads/dm?with=" + "bot:field-helper")
    cid = (dm.get("thread") or dm)["id"]
    call = start_call(meet, cid, bots=["field-helper"])
    assert call["bots"] == [bot]
    with meet.app.state.store.read() as c:
        row = c.execute("SELECT * FROM calls WHERE id=?", (call["id"],)).fetchone()
        assert call_voice.Voice.answers_all(c, row) == bot
    join(meet, call["id"])
    again = post(meet, f"calls/{call['id']}/bots", {"bots": ["field-helper", bot, "bot:field-helper"]})
    assert again["bots"] == [bot]
    missing = post(meet, f"calls/{call['id']}/bots", {"bots": ["no-such-bot"]}, expected=404)
    assert "no-such-bot" in str(missing)
    left = meet.request("DELETE", f"/api/v2/calls/{call['id']}/bots/field-helper", json={}, headers=headers("ana-test"))
    assert left.status_code == 200, left.text
    assert left.json()["bots"] == []


# --- stopping the voice


def test_detach_and_end_stop_the_voice_at_once_and_end_stops_listening(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    join(meet, call_id)
    _speak(meet, call_id, 0)
    response = meet.request("DELETE", f"/api/v2/calls/{call_id}/bots/ops", json={}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    assert media.hushed == [call_id] and _states(meet, call_id) == []
    assert _turns(meet, call["meeting_id"])[0]["skip_reason"] == "bot_detached"

    post(meet, f"calls/{call_id}/bots", {"bots": ["ops"]})
    _speak(meet, call_id, 10_000)
    assert _states(meet, call_id) == [("ops", "thinking", None)]
    ended = post(meet, f"calls/{call_id}/end", {})
    assert ended["state"] == "ended" and ended["voice"] is None and media.hushed[-1] == call_id
    assert _turns(meet, call["meeting_id"])[-1]["status"] == "skipped"
    before = len(_chunks(meet, call["meeting_id"]))
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 20_000)  # heard after End: dropped
    assert meet.app.state.calls.settle() and len(_chunks(meet, call["meeting_id"])) == before


def test_end_answers_ending_while_speech_already_heard_is_transcribed_then_ends(meet, monkeypatch):
    held, release = threading.Event(), threading.Event()

    def transcribe(base, key, audio, **kw):
        held.set()
        assert release.wait(10)
        return SYNTHETIC_SPEECH

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "END_WAIT_SECONDS", 0.05)
    cid = thread(meet)
    call = start_call(meet, cid)
    meet.app.state.calls.ingest(call["id"], "human:ana", PCM_EIGHT_SECONDS, 0)
    assert held.wait(10)
    ending = post(meet, f"calls/{call['id']}/end", {})
    assert ending["state"] == "ending"
    assert get(meet, f"threads/{cid}/calls")["calls"][0]["state"] == "ending"
    meet.app.state.calls.sweep()  # this process is finishing it: the sweep leaves it alone
    assert get(meet, f"calls/{call['id']}")["state"] == "ending"
    release.set()
    assert meet.app.state.calls.settle()
    assert get(meet, f"calls/{call['id']}")["state"] == "ended"
    assert any(t.startswith("Call transcript") and SYNTHETIC_SPEECH in t for t in thread_texts(meet, cid))

    # A call whose End was pressed in a process that is gone is ended by the sweep.
    other = start_call(meet, cid)
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET ending_at=? WHERE id=?", (H.now(), other["id"]))
    meet.app.state.calls.sweep()
    assert meet.app.state.calls.settle() and get(meet, f"calls/{other['id']}")["state"] == "ended"


# --- presence


def test_who_is_in_the_call_comes_from_the_room_and_an_empty_room_ends_after_its_grace(meet, monkeypatch):
    cid = thread(meet)
    call = start_call(meet, cid)
    call_id, media, machine = call["id"], meet.app.state.call_media, meet.app.state.calls
    join(meet, call_id)
    machine.sweep()
    shown = get(meet, f"calls/{call_id}")
    assert shown["live_count"] == 1 and shown["status_source"] == "recorder"  # Tico voice is not counted
    assert [p["in_call"] for p in shown["participants"]] == [True]

    monkeypatch.setattr(media, "participants", lambda room: (_ for _ in ()).throw(call_media.MediaUnavailable()))
    media.rooms["tico-call-" + call_id].discard("human:ana")
    machine.sweep()  # a read LiveKit did not answer changes nothing
    assert get(meet, f"calls/{call_id}")["live_count"] == 1
    monkeypatch.undo()
    meet.app.state.call_media = media
    monkeypatch.setattr(call_media, "transcribe", lambda base, key, audio, **kw: SYNTHETIC_SPEECH)

    machine.sweep()  # everyone left: the call waits for a rejoin
    shown = get(meet, f"calls/{call_id}")
    assert shown["state"] == "live" and shown["live_count"] == 0 and shown["participants"][0]["in_call"] is False
    _backdate(meet, call_id, "meet_empty_at", calls.EMPTY_SECONDS + 1)
    machine.sweep()
    shown = get(meet, f"calls/{call_id}")
    assert (shown["state"], shown["end_reason"]) == ("ended", "empty")


def test_a_call_nobody_ever_joins_ends_unanswered(meet):
    call = start_call(meet, thread(meet))
    _backdate(meet, call["id"], "started_at", calls.NO_ANSWER_SECONDS + 1)
    meet.app.state.calls.sweep()
    shown = get(meet, f"calls/{call['id']}")
    assert (shown["state"], shown["end_reason"]) == ("ended", "no_answer")


# --- the bot limit


def test_the_bot_limit_counts_the_bots_already_in_the_call(meet, monkeypatch):
    monkeypatch.setattr(live_meetings, "CALL_BOT_LIMIT", 1)
    call = start_call(meet, thread(meet))
    post(meet, f"calls/{call['id']}/bots", {"bots": ["ops"]})
    post(meet, f"calls/{call['id']}/bots", {"bots": ["ops"]})  # already in it: not counted twice
    refused = post(meet, f"calls/{call['id']}/bots", {"bots": ["finance"]}, expected=422)
    assert refused["error"]["code"] == "bot_limit"
    assert get(meet, f"calls/{call['id']}")["bots"] == ["ops"]


# --- End, and what it stops


def test_an_end_that_is_refused_leaves_the_call_fully_live(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    _speak(meet, call_id, 0)
    unkeyed = {"Authorization": headers("ana-test")["Authorization"]}
    refused = meet.post(f"/api/v2/calls/{call_id}/end", json={}, headers=unkeyed)
    assert refused.status_code == 422, refused.text  # no Idempotency-Key: nothing was stored
    assert media.hushed == [] and _states(meet, call_id) == [("ops", "thinking", None)]
    assert get(meet, f"calls/{call_id}")["state"] == "live"
    _speak(meet, call_id, 10_000, "Still listening")  # still heard
    assert "Still listening" in [chunk["text"] for chunk in _chunks(meet, call["meeting_id"])]


def test_two_ends_at_once_end_the_call_once_and_nobody_joins_an_ending_call(meet, monkeypatch):
    held, release = threading.Event(), threading.Event()

    def transcribe(base, key, audio, **kw):
        held.set()
        assert release.wait(10)
        return SYNTHETIC_SPEECH

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "END_WAIT_SECONDS", 0.05)
    closes, close = [], calls.Calls._close

    def counted(self, *args, **kwargs):
        closes.append(args[0])
        return close(self, *args, **kwargs)

    monkeypatch.setattr(calls.Calls, "_close", counted)
    call = start_call(meet, thread(meet))
    call_id, machine = call["id"], meet.app.state.calls
    join(meet, call_id)
    machine.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    assert held.wait(10)
    answers, gate = [], threading.Barrier(2)

    def end():
        gate.wait(5)
        answers.append(machine.wind_down(call_id, "human:ana"))

    enders = [threading.Thread(target=end) for _ in range(2)]
    for one in enders:
        one.start()
    for one in enders:
        one.join(10)
    assert answers == [False, False] and closes == [call_id]  # one thread ends it; both answer `ending`
    assert post(meet, f"calls/{call_id}/end", {})["state"] == "ending"
    assert post(meet, f"calls/{call_id}/join", {}, token="ben-test", expected=409)["error"]["code"] == "call_ended"
    assert post(meet, f"calls/{call_id}/token", {}, expected=409)["error"]["code"] == "call_ended"
    with meet.app.state.store.read() as c:
        assert threads.live_calls(c, [call["thread_id"]]) == {}  # the rail shows no live call to join
    release.set()
    assert machine.settle() and closes == [call_id] and get(meet, f"calls/{call_id}")["state"] == "ended"


def test_a_hush_after_speech_was_cleared_to_play_keeps_it_from_playing(meet, monkeypatch):
    call = start_call(meet, _dm(meet), bots=["ops"])
    call_id, media, voice = call["id"], meet.app.state.call_media, meet.app.state.calls.voice
    standing = voice._standing

    def then_detached(*args):
        cleared = standing(*args)
        voice.cancel(call_id, "ops")  # a detach commits just after the check: its hush comes before the speech plays
        return cleared

    monkeypatch.setattr(voice, "_standing", then_detached)
    _speak(meet, call_id, 0)
    _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert media.hushed == [call_id] and media.said == []


# --- the deadline


def test_a_reply_stored_in_time_whose_speech_would_start_late_stays_text(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    _speak(meet, call["id"], 0)  # heard at 1000
    machine = _machine(meet, "ops")
    attempt = _claim(meet, machine, "ops")
    now[0] += call_voice.ANSWER_SECONDS - 1  # stored with a second to spare

    def slow(request):
        now[0] += 11  # its speech is made only after the deadline
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(slow))
    _complete(meet, machine, attempt, "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []
    assert _states(meet, call["id"]) == [("ops", "listening", None)]


def test_a_reply_stored_after_its_deadline_but_before_the_ticker_stays_text(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    _speak(meet, call["id"], 0)
    machine = _machine(meet, "ops")
    attempt = _claim(meet, machine, "ops")
    now[0] += call_voice.ANSWER_SECONDS + 1  # the reply reaches the writer before the ticker ends the turn
    _complete(meet, machine, attempt, "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []
    assert _states(meet, call["id"]) == [("ops", "listening", None)]


# --- the meeting routes on a voice call


def test_the_meeting_routes_keep_to_a_voice_call_one_question_its_bot_limit_and_its_voice(meet, monkeypatch):
    call = start_call(meet, _dm(meet), bots=["ops"])
    call_id, rid, voice = call["id"], call["meeting_id"], meet.app.state.calls.voice
    join(meet, call_id)
    _speak(meet, call_id, 0)
    assert len(_turns(meet, rid)) == 1

    post(meet, f"live-meetings/{rid}/chat", {"text": "Ops, and the budget?"})  # typed while Ops answers: it waits
    seq = get(meet, f"live-meetings/{rid}")["seq"] + 1
    line = {"seq": seq, "speaker": "ana", "start_ms": 30_000, "end_ms": 31_000, "text": "Ops, one more thing"}
    post(meet, f"live-meetings/{rid}/chunks", {"chunks": [line]})
    assert len(_turns(meet, rid)) == 1 and list(voice._found(call_id).waiting) == ["ops"]

    voice.reply(call_id, "ops", "synthetic-chat-reply", "Not the open question.", "synthetic-other-turn")
    assert meet.app.state.call_media.said == [] and voice._found(call_id).open["phase"] == "thinking"

    monkeypatch.setattr(live_meetings, "CALL_BOT_LIMIT", 1)
    refused = post(meet, f"live-meetings/{rid}/bots", {"bots": ["finance"]}, expected=422)
    assert refused["error"]["code"] == "bot_limit"

    response = meet.request("DELETE", f"/api/v2/live-meetings/{rid}/bots/ops", json={}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    assert voice._found(call_id).open is None and meet.app.state.call_media.hushed == [call_id]


# --- what is heard


def test_questions_across_silent_mic_pauses_are_stored_or_ask_for_a_repeat(meet, monkeypatch, caplog):
    stalled, release = threading.Event(), threading.Event()
    answers = iter(["", "Second question", None, "Fourth question", "Fifth question"])

    def transcribe(base, key, audio):
        with wave.open(io.BytesIO(audio)) as clip:
            assert (clip.getframerate(), clip.getnchannels(), clip.getsampwidth()) == (16000, 1, 2)
            assert clip.getnframes() >= 16000 * 1.4
        answer = next(answers)
        if answer is None:
            stalled.set()
            assert release.wait(10)
            return "Superseded question"
        return answer

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "BACKLOG", 1)
    caplog.set_level(logging.INFO, logger="tico.calls")
    call = start_call(meet, _dm(meet), bots=["ops"])
    call_id, meeting_id, identity = call["id"], call["meeting_id"], "human:ana"
    machine, media = meet.app.state.calls, meet.app.state.call_media

    def question(n, *, packets_stop=False):
        audio = SPEECH * 70 + (QUIET if packets_stop else QUIET * 100)
        frame_bytes = call_voice.BYTES_PER_MS * 10
        for offset in range(0, len(audio), frame_bytes):
            start = n * 6000 + offset // call_voice.BYTES_PER_MS
            media.recorders[call_id](identity, audio[offset : offset + frame_bytes], start)
        media.quiet[call_id](identity)

    question(0)
    assert machine.settle()
    repeat = get(meet, f"calls/{call_id}")["voice"]["note"]
    question(1, packets_stop=True)
    assert machine.settle()

    try:
        question(2, packets_stop=True)
        assert stalled.wait(5)
        with machine.lock:
            original = set(machine.pending[call_id])
        question(3)
        with machine.lock:
            later = machine.pending[call_id] - original
        for future in later:
            future.result(5)
        machine.clip_writer.submit(lambda: None).result(5)
        assert [chunk["text"] for chunk in _chunks(meet, meeting_id)] == ["Second question", "Fourth question"]
    finally:
        release.set()

    question(4, packets_stop=True)
    assert machine.settle()
    assert [chunk["text"] for chunk in _chunks(meet, meeting_id)] == [
        "Second question",
        "Fourth question",
        "Fifth question",
    ]
    assert repeat == calls.REPEAT_NOTE
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("call_clip ")]
    fields = [dict(pair.split("=", 1) for pair in line.split()[1:]) for line in lines]
    assert [(entry["n"], entry["outcome"]) for entry in fields] == [
        ("0", "empty"),
        ("1", "stored"),
        ("2", "dropped_backlog"),
        ("3", "stored"),
        ("4", "stored"),
    ]
    assert all(entry.keys() == {"call", "n", "ms", "outcome", "early", "wait_ms"} for entry in fields)
    # 200 ms into each full pause its clip starts transcribing; a clip whose mic packets stopped has no early text
    assert [entry["early"] for entry in fields] == ["hit", "none", "none", "hit", "none"]
    assert all(entry["call"] == call_id and int(entry["ms"]) >= 1400 and int(entry["wait_ms"]) >= 0 for entry in fields)


def test_a_backlog_drop_is_reported_with_every_transcription_worker_busy(meet, monkeypatch, caplog):
    busy, release = threading.Barrier(calls.WORKERS + 1), threading.Event()

    def transcribe(base, key, audio):
        if not release.is_set():
            busy.wait(5)
            assert release.wait(10)
        return SYNTHETIC_SPEECH

    caplog.set_level(logging.INFO, logger="tico.calls")
    monkeypatch.setattr(call_media, "transcribe", transcribe)
    call = start_call(meet, _dm(meet), bots=["ops"])
    call_id, machine = call["id"], meet.app.state.calls
    audio = PCM_ONE_SECOND + SILENCE_ONE_SECOND
    try:
        for n in range(calls.WORKERS):
            machine.ingest(call_id, "human:ana", audio, n * 3000)
        busy.wait(5)
        machine.ingest(call_id, "human:ana", audio, calls.WORKERS * 3000)
        wait_until(lambda: any("outcome=dropped_backlog" in line for line in caplog.messages))
        [line] = [line for line in caplog.messages if line.startswith("call_clip ")]
        assert line.startswith(f"call_clip call={call_id} n=0 ms=1200 outcome=dropped_backlog early=none wait_ms=")
        assert get(meet, f"calls/{call_id}")["voice"]["note"] == calls.REPEAT_NOTE
    finally:
        release.set()
    assert machine.settle()


def test_a_completed_clip_moves_past_a_transcription_at_the_order_deadline(meet, monkeypatch, caplog):
    started, release = threading.Event(), threading.Event()
    now, timers = [1000.0], []

    def transcribe(base, key, audio):
        if not started.is_set():
            started.set()
            assert release.wait(10)
            return "The late question"
        return "The next question"

    def timer(delay, wake, *, args):
        return SimpleNamespace(start=lambda: timers.append((delay, wake, args)), cancel=lambda: None)

    caplog.set_level(logging.INFO, logger="tico.calls")
    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "Timer", timer)
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, meeting_id, machine = call["id"], call["meeting_id"], meet.app.state.calls
    machine.voice.clock = lambda: now[0]
    try:
        machine.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
        assert started.wait(5)
        with machine.lock:
            first = set(machine.pending[call_id])
            machine.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 10_000)
            second = machine.pending[call_id] - first
        for future in second:
            future.result(5)
        machine.clip_writer.submit(lambda: None).result(5)
        [(delay, wake, args)] = timers
        assert delay == calls.CLIP_ORDER_WAIT_SECONDS and _chunks(meet, meeting_id) == []
        now[0] += delay
        wake(*args)
        machine.clip_writer.submit(lambda: None).result(5)
        assert [chunk["text"] for chunk in _chunks(meet, meeting_id)] == ["The next question"]
    finally:
        release.set()
    assert machine.settle()
    assert [line.split(" outcome=")[1].split()[0] for line in caplog.messages if line.startswith("call_clip ")] == [
        "late",
        "stored",
    ]


def test_a_clip_whose_pause_began_is_transcribed_early_and_asks_the_gateway_once(meet, monkeypatch, caplog):
    heard, release, submitted = [], threading.Event(), []

    def transcribe(base, key, audio, **kw):
        heard.append(audio)
        assert release.wait(10)
        return SYNTHETIC_SPEECH

    class Workers(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            submitted.append(fn.__name__)
            return super().submit(fn, *args, **kwargs)

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    caplog.set_level(logging.INFO, logger="tico.calls")
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, meeting_id, machine = call["id"], call["meeting_id"], meet.app.state.calls
    workers = Workers(max_workers=1)  # one worker: a hit must not need a second
    monkeypatch.setattr(machine, "workers", workers)
    try:
        machine.ingest(call_id, "human:ana", PCM_ONE_SECOND, 0)
        machine.ingest(call_id, "human:ana", ms(200, QUIET), 1000)
        wait_until(lambda: len(heard) == 1)  # transcribing while the pause still runs, on the only worker
        machine.ingest(call_id, "human:ana", ms(100, QUIET), 1200)
        machine.ingest(call_id, "human:ana", ms(160, QUIET), 1300)  # the pause ends: the same audio is cut
        assert submitted == ["_transcribe"] and machine.early == {}
        assert machine.speech_pending(call_id) and _chunks(meet, meeting_id) == []  # drain waits for the hit's text
        release.set()
        assert machine.settle()
        assert [chunk["text"] for chunk in _chunks(meet, meeting_id)] == [SYNTHETIC_SPEECH] and len(heard) == 1

        machine.ingest(call_id, "human:ana", PCM_ONE_SECOND + ms(200, QUIET), 5000)
        with machine.lock:
            early = machine.early[(call_id, "human:ana")]["future"]
        assert early.result(5) == SYNTHETIC_SPEECH  # its text is in before the pause ends
        machine.ingest(call_id, "human:ana", ms(260, QUIET), 6200)
        assert machine.settle()
        assert len(_chunks(meet, meeting_id)) == 2 and len(heard) == 2 and submitted == ["_transcribe"] * 2
    finally:
        release.set()
        workers.shutdown(wait=True)
    assert [line.split(" early=")[1].split()[0] for line in caplog.messages if line.startswith("call_clip ")] == [
        "hit",
        "hit",
    ]


def test_speech_resuming_after_its_early_transcription_is_transcribed_again_whole(meet, monkeypatch, caplog):
    stale, release = threading.Event(), threading.Event()

    def transcribe(base, key, audio, **kw):
        if not stale.is_set():  # the early request is slow
            stale.set()
            assert release.wait(10)
        return f"Clip of {len(audio)} bytes"

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    caplog.set_level(logging.INFO, logger="tico.calls")
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, machine = call["id"], meet.app.state.calls
    try:
        machine.ingest(call_id, "human:ana", PCM_ONE_SECOND + ms(200, QUIET), 0)
        with machine.lock:
            early = machine.early[(call_id, "human:ana")]["future"]
        assert stale.wait(5)
        machine.ingest(call_id, "human:ana", PCM_ONE_SECOND + ms(460, QUIET), 1200)  # they go on, then pause
        assert machine.settle()
        whole = len(call_media.wav_bytes(PCM_ONE_SECOND + ms(200, QUIET) + PCM_ONE_SECOND + ms(200, QUIET)))
        assert [chunk["text"] for chunk in _chunks(meet, call["meeting_id"])] == [f"Clip of {whole} bytes"]
        # the unused early request is still out, and holds up neither the call's speech nor its drain
        assert not early.done() and not machine.speech_pending(call_id) and machine.early == {}
    finally:
        release.set()
    early.result(5)

    machine.ingest(call_id, "human:ana", PCM_ONE_SECOND + ms(200, QUIET), 5000)
    assert (call_id, "human:ana") in machine.early
    machine.ingest(call_id, "human:ana", SPEECH, 6200)  # speech resumes: the early transcription is dropped at once
    assert machine.early == {}
    machine.ingest(call_id, "human:ana", ms(200, QUIET), 6220)  # a new pause: its own early text is used
    machine.ingest(call_id, "human:ana", ms(260, QUIET), 6420)
    assert machine.settle() and machine.early == {}
    assert [line.split(" early=")[1].split()[0] for line in caplog.messages if line.startswith("call_clip ")] == [
        "miss",
        "hit",
    ]


def test_sparse_silence_packets_do_not_combine_two_questions(meet):
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, machine = call["id"], meet.app.state.calls
    now = [0.0]

    async def record():
        async def frames():
            size = 10 * call_voice.BYTES_PER_MS
            for start, audio in [
                (0, ms(240, SPEECH)),
                (550, QUIET[:size]),
                (1050, QUIET[:size]),
                (1200, ms(240, SPEECH)),
            ]:
                for offset in range(0, len(audio), size):
                    now[0] = (start + offset // call_voice.BYTES_PER_MS) / 1000
                    frame = audio[offset : offset + size]
                    yield SimpleNamespace(frame=SimpleNamespace(data=frame, samples_per_channel=len(frame) // 2))

        loop = SimpleNamespace(time=lambda: now[0], call_later=asyncio.get_running_loop().call_later)
        sdk = SimpleNamespace(AudioStream=lambda *args, **kwargs: frames())
        recorder = call_media.Recorder(sdk, loop, "", "", machine._audio_for(call_id), machine._quiet_for(call_id))
        recorder.joined_at = 0
        await recorder._listen(None, "human:ana")

    asyncio.run(record())
    assert machine.settle()
    with meet.app.state.store.read() as c:
        starts = c.execute(
            "SELECT start_ms FROM live_meeting_chunks WHERE meeting_id=? ORDER BY seq", (call["meeting_id"],)
        ).fetchall()
    assert [row[0] for row in starts] == [0, 1000]


def test_a_clip_storage_failure_has_its_own_outcome_and_the_next_clip_stores(meet, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tico.calls")
    call = start_call(meet, thread(meet), speak_replies=False)

    def refuse(*args, **kwargs):
        raise RuntimeError("storage failed")

    with monkeypatch.context() as failed:
        failed.setattr(live_meetings, "append_chunks", refuse)
        _speak(meet, call["id"], 0)
    _speak(meet, call["id"], 5000)
    assert len(_chunks(meet, call["meeting_id"])) == 1
    assert [line.split(" outcome=")[1].split()[0] for line in caplog.messages if line.startswith("call_clip ")] == [
        "store_failed",
        "stored",
    ]


def test_call_clip_logging_writes_once_with_a_root_stdout_handler():
    output = subprocess.check_output(
        [
            sys.executable,
            "-c",
            """import logging, sys
from uvicorn import Config
from backend.server import _logging_config

root = logging.getLogger()
root.setLevel(logging.INFO)
root.addHandler(logging.StreamHandler(sys.stdout))
Config(None, log_config=_logging_config('info'))
logging.getLogger('tico.calls').info('call_clip outcome=stored')
""",
        ],
        text=True,
    )
    assert output.count("call_clip outcome=stored") == 1


def test_a_backlog_of_clips_is_bounded_and_freed_and_a_question_heard_too_long_ago_is_not_asked(meet, monkeypatch):
    release, lock, texts = threading.Event(), threading.Lock(), iter(f"Clip {n}" for n in range(1, 100))

    def transcribe(base, key, audio, **kw):
        assert release.wait(10)
        with lock:
            return next(texts)

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "BACKLOG", 2, raising=False)
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, machine = call["id"], meet.app.state.calls
    for n in range(4):  # four utterances while the Gateway is slow: the two oldest are dropped
        machine.ingest(call_id, "human:ana", PCM_ONE_SECOND * 2 + SILENCE_ONE_SECOND, n * 10_000)
    release.set()
    assert machine.settle()
    assert len(_chunks(meet, call["meeting_id"])) == 2
    assert machine.pending.get(call_id) is None and machine.order[call_id]["queue"] == []  # nothing kept once stored

    monkeypatch.setattr(calls, "BACKLOG", 4, raising=False)
    dm = start_call(meet, _dm(meet), bots=["ops"])
    voice, now = machine.voice, [1000.0]
    voice.clock = lambda: now[0]

    def late(base, key, audio, **kw):
        now[0] += call_voice.ANSWER_SECONDS + 1  # transcribed long after it was said
        return "Ops, can you take the review?"

    monkeypatch.setattr(call_media, "transcribe", late)
    machine.ingest(dm["id"], "human:ana", PCM_ONE_SECOND * 2 + SILENCE_ONE_SECOND, 0)
    assert machine.settle()
    assert _turns(meet, dm["meeting_id"]) == [] and get(meet, f"calls/{dm['id']}")["voice"]["note"] == calls.REPEAT_NOTE


def test_clips_are_stored_in_the_order_people_began_saying_them(meet, monkeypatch):
    monkeypatch.setattr(
        call_media, "transcribe", lambda base, key, audio, **kw: "Ana's long point" if len(audio) > 80_000 else "Ben"
    )
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, machine = call["id"], meet.app.state.calls
    machine.ingest(call_id, "human:ana", PCM_ONE_SECOND * 4, 0)  # Ana is still talking
    machine.ingest(call_id, "human:ben", PCM_ONE_SECOND + SILENCE_ONE_SECOND, 2000)  # Ben says something short
    assert machine.settle()
    machine.ingest(call_id, "human:ana", SILENCE_ONE_SECOND, 4000)  # Ana pauses
    assert machine.settle()
    assert [chunk["text"] for chunk in _chunks(meet, call["meeting_id"])] == ["Ana's long point", "Ben"]


def test_in_a_group_dm_with_two_people_and_a_bot_the_bot_answers_only_when_named(meet):
    call = start_call(meet, thread(meet), bots=["ops"])  # Ana, Ben and Ops
    _speak(meet, call["id"], 0, "The rollout needs a review")
    assert _turns(meet, call["meeting_id"]) == []
    _speak(meet, call["id"], 10_000, "Ops, can you take it?")
    assert [turn["bot"] for turn in _turns(meet, call["meeting_id"])] == ["ops"]


def test_a_speaker_whose_audio_stops_has_what_they_said_sent_without_the_sweep(meet):
    call = start_call(meet, thread(meet), speak_replies=False)
    machine, media = meet.app.state.calls, meet.app.state.call_media
    machine.ingest(call["id"], "human:ana", PCM_ONE_SECOND * 2, 0)  # then muted: no pause is ever heard
    assert machine.settle() and _chunks(meet, call["meeting_id"]) == []
    media.quiet[call["id"]]("human:ana")  # the media loop's timer after their last frame
    assert machine.settle() and [chunk["text"] for chunk in _chunks(meet, call["meeting_id"])] == [SYNTHETIC_SPEECH]


@pytest.mark.parametrize("end", ["timer", "sweep", "track"])
def test_missing_mic_packets_give_a_fragment_its_full_pause(meet, fake_rtc, end):
    call = start_call(meet, thread(meet), speak_replies=False)
    machine, fake = meet.app.state.calls, meet.app.state.call_media
    call_id, meeting_id, identity = call["id"], call["meeting_id"], "human:ana"
    now = [1000.0]
    machine.voice.clock = lambda: now[0]
    on_audio, on_quiet = fake.recorders[call_id], fake.quiet[call_id]
    fragment = ms(300, SPEECH)

    if end == "sweep":
        on_audio(identity, fragment, 0)
        now[0] += 0.5
        machine.flush(idle=True)
        assert machine.settle() and _chunks(meet, meeting_id) == []
        now[0] += 0.201
        machine.flush(idle=True)
    else:
        heard, flushed = threading.Event(), threading.Event()

        def feed(*args):
            delay = on_audio(*args)
            heard.set()
            return delay

        def flush(who):
            on_quiet(who)
            flushed.set()

        live_media = call_media.LiveKitMedia(CONFIG)
        live_media.start_recorder(call_id, "tico-call-test", feed, flush)
        loop = live_media.loop
        loop.time = lambda: now[0]
        track = fake_rtc.hear(loop, call_media.RECORDER_PREFIX + call_id, identity, [fragment], held=True)
        release = track.release

        async def advance(at):
            now[0] = at
            marker = loop.create_future()
            loop.call_at(at, marker.set_result, None)
            await marker

        try:
            assert heard.wait(5), "the recorder did not receive the microphone fragment"
            asyncio.run_coroutine_threadsafe(advance(1000.5), loop).result(5)
            assert not flushed.is_set()
            if end == "track":
                release.set()
            else:
                asyncio.run_coroutine_threadsafe(advance(1000.701), loop).result(5)
            assert flushed.wait(5), "the recorder did not flush the microphone fragment"
        finally:
            release.set()
            live_media.stop_recorder(call_id)

    assert machine.settle() and [chunk["text"] for chunk in _chunks(meet, meeting_id)] == [SYNTHETIC_SPEECH]


# --- two bots, the voice cap and the ticker


def test_taking_out_a_waiting_bot_leaves_the_one_speaking_alone(meet, monkeypatch):
    call = start_call(meet, thread(meet), bots=["ops", "finance"])
    call_id, media, machine = call["id"], meet.app.state.call_media, meet.app.state.calls
    join(meet, call_id)
    playing, release, said = threading.Event(), threading.Event(), []

    def say(call_id, pcm, rate, started=None, mark=None):
        started()
        playing.set()
        assert release.wait(10)
        said.append(pcm)
        return 100

    monkeypatch.setattr(media, "say", say)
    _speak(meet, call_id, 0, "Ops, can you take the review?")
    _speak(meet, call_id, 10_000, "Finance, what does it cost?")
    worker = _machine(meet, "ops")
    attempt = _claim(meet, worker, "ops")
    worker_headers = headers(worker["token"])
    body = {"outcome": "completed", "text": "Ops can take the review. It starts on Monday morning.", "last_seq": 0}
    assert meet.post(f"/api/v2/attempts/{attempt['id']}/complete", json=body, headers=worker_headers).status_code == 200
    assert playing.wait(10)
    response = meet.request("DELETE", f"/api/v2/calls/{call_id}/bots/finance", json={}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    release.set()
    assert machine.settle()
    assert len(said) == 2 and media.hushed == []  # both of Ops's sentences played
    assert _states(meet, call_id) == [("ops", "listening", None)]


def test_speech_is_never_made_past_the_voice_cap_or_for_a_call_already_ending(meet, monkeypatch):
    made = []

    def speech(request):
        made.append(json.loads(request.content)["input"])
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(speech))
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    first, second = "Ops can take the review this week.", "It starts on Monday morning at nine."
    room = call_voice.estimate_ms(first) + call_voice.estimate_ms(second) // 2  # the first fits, not both
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET voice_ms=? WHERE id=?", (call_voice.VOICE_CAP_MS - room, call_id))
    machine = _machine(meet, "ops")
    _speak(meet, call_id, 0)
    _answer(meet, machine, "ops", f"{first} {second}")
    assert made == [first] and len(media.said) == 1  # the second was never made

    with meet.app.state.store.transaction() as c:  # too little left for even one sentence
        c.execute("UPDATE calls SET voice_ms=? WHERE id=?", (call_voice.VOICE_CAP_MS - 10, call_id))
    _speak(meet, call_id, 10_000)
    _answer(meet, machine, "ops", first)
    assert made == [first] and len(media.said) == 1

    with meet.app.state.store.transaction() as c:  # End is in before the reply is spoken: nothing is made
        c.execute("UPDATE calls SET voice_ms=0 WHERE id=?", (call_id,))
    _speak(meet, call_id, 20_000)
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET ending_at=? WHERE id=?", (H.now(), call_id))
    _answer(meet, machine, "ops", first)
    assert made == [first] and len(media.said) == 1


def test_the_voice_ticker_takes_the_writer_only_when_something_changed(meet, monkeypatch):
    call = start_call(meet, _dm(meet), bots=["ops"])
    voice, store, now = meet.app.state.calls.voice, meet.app.state.store, [1000.0]
    voice.clock = lambda: now[0]
    _speak(meet, call["id"], 0)
    writes, transaction = [], store.transaction

    def counted(*args, **kwargs):
        writes.append(1)
        return transaction(*args, **kwargs)

    monkeypatch.setattr(store, "transaction", counted)
    for _ in range(3):
        voice.tick()  # Ops is thinking, well inside its time
    assert writes == []
    now[0] += call_voice.ANSWER_SECONDS
    voice.tick()
    assert writes and _turns(meet, call["meeting_id"])[0]["skip_reason"] == "voice_deadline"


def test_the_gateway_voices_are_read_when_the_call_starts_and_a_reply_never_waits_on_them(meet, monkeypatch):
    reads, made = [], []
    monkeypatch.setattr(call_media, "voices", lambda base, key: reads.append(base) or ["acme-alto", "acme-bass"])
    monkeypatch.setattr(
        call_media, "cached_voices", lambda base: ["acme-alto", "acme-bass"] if reads else None, raising=False
    )

    def synthesize(request):
        made.append(json.loads(request.content)["voice"])
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(synthesize))
    call = start_call(meet, _dm(meet), bots=["ops"])
    voice = meet.app.state.calls.voice
    voice.makers.submit(lambda: None).result(5)
    wait_until(lambda: reads == ["https://gateway.acme.example/v1"])  # read as the call starts
    _speak(meet, call["id"], 0)
    _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert made == [call_media.voice_for("ops", ["acme-alto", "acme-bass"])]


# --- rollout


def test_a_start_retried_from_before_voice_calls_is_answered_from_its_first_answer(meet):
    from backend.store import digest, encode

    cid = thread(meet)
    first = post(meet, f"threads/{cid}/calls", {"title": "Acme call"}, key="synthetic-start-key")
    stored = {"title": "Acme call", "speak_replies": False, "provider": "auto"}  # how an older server hashed it
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE idempotency SET request_hash=? WHERE key=?", (digest(encode(stored)), "synthetic-start-key"))
    again = post(meet, f"threads/{cid}/calls", {"title": "Acme call"}, key="synthetic-start-key")
    assert again["id"] == first["id"]
    refused = post(meet, f"threads/{cid}/calls", {"title": "Other"}, key="synthetic-start-key", expected=409)
    assert refused["error"]["code"] == "idempotency_conflict"


# --- helpers


def _dm(api):
    """A DM between Ana and the Ops bot: a call in it with Ops is a 1:1 bot call."""
    with api.app.state.store.transaction() as c:
        return H.open_conversation(c, "human:ana", ["bot:ops"], kind="chat", subject="Ops")["id"]


def _speak(api, call_id, start_ms, text=None):
    """One utterance, then a pause: transcribed (as `text` when given) and stored."""
    if text is not None:
        call_media_transcribe = call_media.transcribe
        call_media.transcribe = lambda base, key, audio, **kw: text
    try:
        api.app.state.calls.ingest(call_id, "human:ana", PCM_ONE_SECOND * 2 + SILENCE_ONE_SECOND, start_ms)
        assert api.app.state.calls.settle()
    finally:
        if text is not None:
            call_media.transcribe = call_media_transcribe


def _machine(api, bot, *, resident=False, subscription=True, label="Test Mac", signed_in=True, legacy=False):
    credential_setup(api)
    company(api)
    default = get(api, "providers")["default"]
    on(api, bot, default["runtime"], default["model"])
    caps = RESIDENT_CAPS if resident else VOICE_CAPS
    if legacy:
        caps = tuple(cap for cap in caps if cap != PAYER_CAPABILITY)
    worker = machine(api, signed_in=signed_in and not legacy, bot=bot, caps=caps, label=label)
    if subscription:
        sid = add(api, name=label)["id"]
        if legacy:
            give(api, worker, default["runtime"], sid)
        pick(api, bot, default["runtime"], sid)
    return worker


def _answer(api, machine, bot, text):
    """The bot's run answers its next meeting turn, as the runner does."""
    _complete(api, machine, _claim(api, machine, bot), text)


def _claim(api, machine, bot):
    attempt = post(api, "jobs/claim", {"bot": bot}, token=machine["token"])["attempt"]
    assert attempt, "no turn was queued for the bot"
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-call-turn"}, token=machine["token"])
    return attempt


def _complete(api, machine, attempt, text):
    response = api.post(
        f"/api/v2/attempts/{attempt['id']}/complete",
        json={"outcome": "completed", "text": text, "last_seq": 0},
        headers=headers(machine["token"]),
    )
    assert response.status_code in (200, 409), response.text  # a run canceled under it may be refused
    assert api.app.state.calls.settle()


def _states(api, call_id):
    voice = get(api, f"calls/{call_id}")["voice"] or {"bots": []}
    return [(b["slug"], b["state"], b["caption"]) for b in voice["bots"]]


def _turns(api, meeting_id):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT id,bot,status,skip_reason FROM live_meeting_turns WHERE meeting_id=? ORDER BY created_at,id",
                (meeting_id,),
            )
        ]


def _chunks(api, meeting_id):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT seq,text FROM live_meeting_chunks WHERE meeting_id=? ORDER BY seq", (meeting_id,)
            )
        ]


def _backdate(api, call_id, column, seconds):
    stamp = calls._stamp(datetime.now(timezone.utc) - timedelta(seconds=seconds))
    with api.app.state.store.transaction() as c:
        c.execute(f"UPDATE calls SET {column}=? WHERE id=?", (stamp, call_id))


@pytest.fixture(autouse=True)
def _quiet_voice(meet):
    """The voice ticker is off in these tests (the meet fixture): each test ticks it when it means to."""
    yield
    voice = meet.app.state.calls.voice
    voice.stop()
    # Stopping cancels a question still being thought about, and its "canceled" turn line is written off this thread
    # (Voice._side): wait for it, or it can still hold a pooled connection when the connection guard checks.
    assert voice.settle()


# A call's pieces as speech recognition cuts them (#4916), made up: each piece's text and where its clip starts and
# ends in the call, in ms. The gaps between voiced frames join 1+2 (1.1 s), 4+5 (0.66 s) and 7+8 (0.85 s), and split the
# rest; one question came out as pieces at every "um".
RECORDED_CALL = [
    ("Sí.", 2000, 3400),
    ("Can you hear me?", 4100, 5000),
    ("Uh, I think the line dropped, didn't it?", 20000, 23000),
    ("Um, could you check", 40000, 41500),
    ("Like, is there one report that I should", 41760, 44500),
    ("Uh, I was thinking about", 53000, 55300),
    ("Which is the quickest", 61000, 61950),
    ("way to export.", 62400, 63500),
]


def _resident_dm(meet, monkeypatch):
    """A 1:1 call with Ops on a resident session, with the real end of a turn and the voice's clock in hand."""
    monkeypatch.setattr(call_voice, "TURN_END_MS", 1200)
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    voice, now = meet.app.state.calls.voice, [0.0]
    voice.clock = lambda: now[0]
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    return call, voice, now, f"attempts/{attempt['id']}", worker["token"]


def _replay(meet, monkeypatch, call_id, voice, now, pieces, after_tick=lambda: None):
    """Feed a call's speech in order, one 20 ms frame at a time arriving as it ends on the voice's clock (call-relative),
    ticking every 100 ms: loud frames where a piece's speech was (its clip less the PREROLL_MS of quiet the cut keeps at
    each end), quiet between. Each clip is transcribed as the piece its length matches."""
    loud, quiet, frame = PCM_ONE_SECOND[:640], bytes(640), call_voice.FRAME_MS
    pre = call_voice.PREROLL_MS
    spans = [(start + pre, end - pre) for _, start, end in pieces]

    def transcribe(base, key, audio, **kw):
        ms = len(audio) // 32
        return min(pieces, key=lambda p: abs(p[2] - p[1] - ms))[0]

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    calls = meet.app.state.calls
    for at in range(0, pieces[-1][2] + 3000, frame):
        now[0] = (at + frame) / 1000
        calls.ingest(call_id, "human:ana", loud if any(a <= at < b for a, b in spans) else quiet, at)
        if (at + frame) % 100 == 0:
            assert calls.settle()
            voice.tick()
            after_tick()


def test_a_recorded_calls_pieces_are_asked_as_the_persons_turns_and_each_answered_once(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    asked, seq = [], [0]

    def answer():
        turn = post(meet, f"{path}/inputs", {}, token)["call_voice"].get("turn")
        if not turn:
            return
        asked.append((turn["text"], now[0]))
        seq[0] += 2
        events = [
            {"seq": seq[0] - 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Sure. "}},
            {"seq": seq[0], "kind": "message", "payload": {"voice_turn": turn["id"], "text": "Sure.", "final": True}},
        ]
        post(meet, f"{path}/events", {"events": events}, token)
        assert meet.app.state.calls.settle()

    _replay(meet, monkeypatch, call["id"], voice, now, RECORDED_CALL, answer)
    assert [text for text, _ in asked] == [
        "Sí. Can you hear me?",
        "Uh, I think the line dropped, didn't it?",
        "Um, could you check Like, is there one report that I should",
        "Uh, I was thinking about",
        "Which is the quickest way to export.",
    ]
    # Each is asked on the first tick TURN_END_MS after its last word (its clip's end less the cut's quiet tail).
    ends = [RECORDED_CALL[i][2] for i in (1, 2, 4, 5, 7)]
    for (_, at), end in zip(asked, ends, strict=True):
        waited = round(at * 1000) - (end - call_voice.PREROLL_MS)  # ms on the call's clock
        assert call_voice.TURN_END_MS <= waited < call_voice.TURN_END_MS + 150, (at, end)
    assert [t["status"] for t in _turns(meet, call["meeting_id"])] == ["replied"] * len(asked)


def _frames(api, call_id, now, start_ms, pcm):
    """Feed `pcm` from `start_ms` on the audio timeline one 20 ms frame at a time, each arriving as it ends on the
    voice's clock (call-relative), as a live recorder delivers it."""
    step = call_voice.FRAME_MS * call_voice.BYTES_PER_MS
    for i in range(0, len(pcm), step):
        at = start_ms + i // call_voice.BYTES_PER_MS
        now[0] = (at + call_voice.FRAME_MS) / 1000
        api.app.state.calls.ingest(call_id, "human:ana", pcm[i : i + step], at)


def _say(api, call_id, now, start_ms, text, *, quiet_ms=600):
    """One second of speech at `start_ms` on the call's audio timeline, then `quiet_ms` of quiet, frame by frame as it
    arrives (`_frames`), the voice's clock at its end; transcribed as `text`."""
    original = call_media.transcribe
    call_media.transcribe = lambda base, key, audio, **kw: text
    try:
        _frames(api, call_id, now, start_ms, PCM_ONE_SECOND + bytes(32 * quiet_ms))
        assert api.app.state.calls.settle()
    finally:
        call_media.transcribe = original


def _nonresident_dm(meet, monkeypatch):
    monkeypatch.setattr(call_voice, "TURN_END_MS", 1200)
    voice, now = meet.app.state.calls.voice, [0.0]
    voice.clock = lambda: now[0]
    call = start_call(meet, _dm(meet), bots=["ops"])
    return call, voice, now, _machine(meet, "ops")


def test_a_one_to_one_turn_goes_joined_to_a_runner_without_a_resident_session_and_to_its_retry(meet, monkeypatch):
    call, voice, now, machine_ = _nonresident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest")
    _say(meet, call["id"], now, 1600, "way to export.", quiet_ms=1000)  # 0.6 s after the first: the same turn
    voice.tick()
    assert _turns(meet, call["meeting_id"]) == []  # quiet 1 s: the turn goes on
    now[0] += 0.25
    voice.tick()
    joined = encode({"question": "Which is the quickest way to export."})[1:-1]
    attempt = _claim(meet, machine_, "ops")
    assert joined in attempt["message"]["body"]
    _complete(meet, machine_, attempt, "")  # an empty reply is asked again, the same whole question
    assert joined in _claim(meet, machine_, "ops")["message"]["body"]


def test_a_continuation_still_being_stored_keeps_the_earlier_piece_from_being_asked_alone(meet, monkeypatch):
    call, voice, now, machine_ = _nonresident_dm(meet, monkeypatch)
    calls = meet.app.state.calls
    _say(meet, call["id"], now, 0, "Which is the quickest")
    entered, release = threading.Event(), threading.Event()
    store = calls._store_clip

    def slow_store(call_id, clip):
        entered.set()
        assert release.wait(10)
        return store(call_id, clip)

    monkeypatch.setattr(calls, "_store_clip", slow_store)
    monkeypatch.setattr(call_media, "transcribe", lambda base, key, audio, **kw: "way to export.")
    calls.ingest(call["id"], "human:ana", PCM_ONE_SECOND + bytes(32 * 1000), 1600)  # 0.6 s on: the same turn
    assert entered.wait(10)  # its text is in and on its way to the router
    now[0] = 5.0  # quiet long since: only the piece being stored holds the turn open
    voice.tick()
    assert _turns(meet, call["meeting_id"]) == []
    release.set()
    assert calls.settle()
    [turn] = _turns(meet, call["meeting_id"])
    body = _claim(meet, machine_, "ops")["message"]["body"]
    assert encode({"question": "Which is the quickest way to export."})[1:-1] in body


def test_a_gathered_turn_goes_with_its_bot_and_named_or_typed_turns_keep_their_prompt(meet, monkeypatch):
    call, voice, now, machine_ = _nonresident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Can you look at the, um,")
    assert voice._found(call["id"]).gathering
    gone = meet.request("DELETE", f"/api/v2/calls/{call['id']}/bots/ops", json={}, headers=headers("ana-test"))
    assert gone.status_code == 200, gone.text
    assert voice._found(call["id"]).gathering == []  # detached: its turn goes with it
    # A typed line keeps today's prompt: no joined question in it.
    attached = post(meet, f"calls/{call['id']}/bots", {"bots": ["ops"]})
    assert attached["bots"] == ["ops"]
    post(meet, f"live-meetings/{call['meeting_id']}/chat", {"text": "Ops, what is on today?"})
    assert '"question"' not in _claim(meet, machine_, "ops")["message"]["body"]
    post(meet, f"calls/{call['id']}/end", {})
    # A group call asks a named bot as before: no joined question in its prompt.
    group = start_call(meet, thread(meet), bots=["ops"])
    _say(meet, group["id"], now, 0, "Ops, can you check the freight window?")
    assert '"question"' not in _claim(meet, machine_, "ops")["message"]["body"]


def test_a_follow_up_waits_while_the_persons_turn_is_being_gathered(meet, monkeypatch):
    call, voice, now, _path, _token = _resident_dm(meet, monkeypatch)
    now[0] = 10.0
    _speak(meet, call["id"], 0, "Can you look at the, um,")
    voice.follow_up(call["id"], "ops", "follow-up-1", "The freight window is Friday.")
    voice.tick()
    assert len(voice._found(call["id"]).follow_ups) == 1  # not taken up: the person still has the floor
    now[0] += call_voice.TURN_END_MS / 1000 + 0.001
    voice.tick()  # their turn is asked; the follow-up waits behind its answer
    assert len(voice._found(call["id"]).follow_ups) == 1 and len(_turns(meet, call["meeting_id"])) == 1


def _first_question(meet, call, voice, now, path, token):
    """Ana asks a first question and the resident takes it up: it stays open, being answered."""
    _say(meet, call["id"], now, 0, "First question?", quiet_ms=1300)
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "First question?"
    return turn


def _finish(meet, path, token, turn):
    events = [
        {"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Sure. "}},
        {"seq": 2, "kind": "message", "payload": {"voice_turn": turn["id"], "text": "Sure.", "final": True}},
    ]
    post(meet, f"{path}/events", {"events": events}, token)
    assert meet.app.state.calls.settle()


def test_a_finished_turn_waits_for_the_person_to_stop_before_it_is_asked(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    first = _first_question(meet, call, voice, now, path, token)
    _say(meet, call["id"], now, 2300, "Next, the freight window.")  # while the bot answers: a turn of its own
    _say(meet, call["id"], now, 4600, "And the docks.")  # 1.3 s after it: a turn after it, the first one finished
    _finish(meet, path, token, first)
    now[0] = 5.6 + 0.7  # 0.7 s since her last word: she may go on
    voice.tick()
    assert len(_turns(meet, call["meeting_id"])) == 1  # the finished turn waits too
    now[0] = 5.6 + call_voice.TURN_END_MS / 1000 + 0.01
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "Next, the freight window."  # the two turns stay apart, the older first


def test_a_pause_under_the_turns_end_joins_by_the_voiced_frames_not_the_clips_padding(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    calls = meet.app.state.calls
    with monkeypatch.context() as m:
        m.setattr(call_media, "transcribe", lambda base, key, audio, **kw: "Which is the quickest")
        _frames(meet, call["id"], now, 0, PCM_ONE_SECOND)
        calls.flush(call["id"])  # cut where the speech ends (muted): no quiet tail on the clip
        assert calls.settle()
    with monkeypatch.context() as m:
        m.setattr(call_media, "transcribe", lambda base, key, audio, **kw: "way to export.")
        # 1.1 s after the last word: quiet, then speech and quiet.
        _frames(meet, call["id"], now, 1200, bytes(32 * 900) + PCM_ONE_SECOND + bytes(32 * 1300))
        assert calls.settle()
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "Which is the quickest way to export."


def _bodies(c, meeting_id):
    return [
        r[0]
        for r in c.execute(
            "SELECT m.body FROM messages m JOIN live_meeting_turns t ON t.id=json_extract(m.refs,'$.live_meeting.turn_id') "
            "WHERE t.meeting_id=? ORDER BY m.created_at",
            (meeting_id,),
        )
    ]


def test_a_turn_keeps_whether_it_was_gathered_whatever_the_roster_does_after(meet, monkeypatch):
    from backend.modules.channels.calls import call_sessions

    call, voice, now, _path, _token = _resident_dm(meet, monkeypatch)
    rid, joined = call["meeting_id"], encode({"question": "Which is the quickest way to export."})[1:-1]
    _say(meet, call["id"], now, 0, "Which is the quickest")
    _say(meet, call["id"], now, 1600, "way to export.", quiet_ms=1300)
    voice.tick()  # asked while 1:1: a gathered turn
    post(meet, f"live-meetings/{rid}/bots", {"bots": ["finance"]})  # then a second bot joins
    with meet.app.state.store.transaction() as c:  # its resident is gone: it goes to a runner as a request
        call_sessions.dispatch_pending(c, rid, "ops")
        assert any(joined in body for body in _bodies(c, rid))
    # A call with two bots asks a named turn as today, and it stays so once the call is 1:1 again.
    post(meet, f"calls/{call['id']}/end", {})
    group = start_call(meet, call["thread_id"], bots=["ops", "finance"])
    _say(meet, group["id"], now, 0, "Ops, is the freight window open?", quiet_ms=1300)
    [named] = _turns(meet, group["meeting_id"])
    left = meet.request("DELETE", f"/api/v2/calls/{group['id']}/bots/finance", json={}, headers=headers("ana-test"))
    assert left.status_code == 200, left.text
    with meet.app.state.store.transaction() as c:
        call_sessions.dispatch_pending(c, group["meeting_id"], "ops")
        source = c.execute("SELECT source_key FROM live_meeting_turns WHERE id=?", (named["id"],)).fetchone()[0]
        assert not source.startswith(call_voice.GATHERED_SOURCE)
        bodies = _bodies(c, group["meeting_id"])
    assert bodies and not any('"question"' in body for body in bodies)


def test_a_write_that_fails_after_its_turn_was_reserved_puts_the_turn_back(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest way to export?", quiet_ms=1000)
    enqueue = voice._enqueue

    def refused(*args, **kwargs):
        raise RuntimeError("the write failed")

    monkeypatch.setattr(voice, "_enqueue", refused)
    now[0] += 0.3
    with pytest.raises(RuntimeError):
        voice.tick()
    state = voice._found(call["id"])
    assert state.open is None and [t["question"]["text"] for t in state.gathering] == [
        "Which is the quickest way to export?"
    ]
    monkeypatch.setattr(voice, "_enqueue", enqueue)
    voice.tick()
    assert (
        post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest way to export?"
    )


def test_a_recorder_that_reconnects_on_a_new_timeline_does_not_run_turns_together(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    calls = meet.app.state.calls
    _say(meet, call["id"], now, 50_000, "Which is the quickest", quiet_ms=600)  # quiet 0.6 s: the turn goes on
    calls.flush(call["id"])  # the recorder reconnects: its timeline starts again at 0
    calls.buffers.clear()
    now[0] += 2.0  # 2.6 s after the last word on the call's own clock
    with monkeypatch.context() as m:
        m.setattr(call_media, "transcribe", lambda base, key, audio, **kw: "Can you hear me?")
        before = now[0]
        now[0] = before + 2.3
        calls.ingest(call["id"], "human:ana", PCM_ONE_SECOND + bytes(32 * 1300), 0)
        assert calls.settle()
    now[0] += call_voice.TURN_END_MS / 1000  # quiet since that piece arrived
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "Which is the quickest"  # two turns, not one run together
    assert [t["question"]["text"] for t in voice._found(call["id"]).gathering] == ["Can you hear me?"]


def test_a_failure_after_the_turn_is_written_puts_it_back_at_the_head(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest way to export?", quiet_ms=1000)

    def refused(*args, **kwargs):
        raise RuntimeError("the write failed after the turn was written")

    with monkeypatch.context() as m:
        m.setattr(events, "queue_voice_inputs", refused)  # after the turn's row is written, in the same transaction
        now[0] += 0.3
        with pytest.raises(RuntimeError):
            voice.tick()
    state = voice._found(call["id"])
    assert state.open is None and [t["question"]["text"] for t in state.gathering] == [
        "Which is the quickest way to export?"
    ]
    assert _turns(meet, call["meeting_id"]) == []  # rolled back with it
    voice.tick()
    assert (
        post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest way to export?"
    )


def test_a_gap_of_exactly_the_turns_end_starts_a_new_turn(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest", quiet_ms=600)  # last loud frame arrives at 1000
    _say(meet, call["id"], now, 2180, "way to export.", quiet_ms=1300)  # first arrives at 2200: 1200 ms on
    voice.tick()
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest"
    assert [t["question"]["text"] for t in voice._found(call["id"]).gathering] == ["way to export."]


def test_a_clip_from_before_the_recorder_reconnected_still_comes_first(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    hub, release = meet.app.state.calls, threading.Event()

    def transcribe(base, key, audio, **kw):
        if len(audio) // 32 > 1500:  # the older, longer clip: its text is slow to come
            assert release.wait(10)
            return "Older piece."
        return "Newer piece."

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    now[0] = 52.0
    hub.ingest(call["id"], "human:ana", PCM_ONE_SECOND + PCM_ONE_SECOND[: 32 * 500] + bytes(32 * 600), 50_000)
    # The recorder reconnects: its timeline starts again at 0. Within CLIP_ORDER_WAIT_SECONDS of the older clip, so the
    # newer one's text waits for it whichever transcription finishes first (later, the older would be dropped as late).
    now[0] = 52.0 + calls.CLIP_ORDER_WAIT_SECONDS - 2
    hub.ingest(call["id"], "human:ana", PCM_ONE_SECOND + bytes(32 * 1300), 0)
    release.set()
    assert hub.settle()
    now[0] += call_voice.TURN_END_MS / 1000  # quiet since the newer piece arrived
    voice.tick()
    # In the order said, two turns: the older asked first, the newer waiting behind it.
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Older piece."
    assert [t["question"]["text"] for t in voice._found(call["id"]).gathering] == ["Newer piece."]


class _Capture(calls.Calls):
    """Calls' ingest alone, fed by a real recorder (call_media.Recorder) on a clock in hand: each clip's voiced span is
    gathered as a 1:1 turn."""

    def __init__(self, clock):
        self.lock = threading.RLock()
        self.closing, self.buffers, self.voiced = set(), {}, {}
        self.voice = SimpleNamespace(clock=lambda: clock[0] / 1000, human_speaking=lambda _: None)
        self.gathered = call_voice.CallVoice()

    def _submit(self, call_id, identity, buffer):
        question = {"text": "newer" if self.gathered.gathering else "older"}
        question.update(voiced_from=buffer["voiced_from"], voiced_to=buffer["voiced_to"])
        call_voice.Voice._gather(self.gathered, "ops", question)

    def _transcribe_early(self, *args):
        pass

    def _drop_early(self, *args):
        pass


def _record(schedules):
    """Replay frames into a real recorder: each schedule one listen, each entry the clock in ms it arrives at, or
    (ms, pcm). Frames delivered in a burst (many at one clock) run the recorder's timeline ahead of the clock."""
    clock, loud = [0], (2000).to_bytes(2, "little", signed=True) * 320

    class Stream:
        def __init__(self, schedule, **kwargs):
            self.schedule = schedule

        async def __aiter__(self):
            for entry in self.schedule:
                ms, data = entry if isinstance(entry, tuple) else (entry, loud)
                clock[0] = ms
                yield SimpleNamespace(frame=SimpleNamespace(data=data, samples_per_channel=320))

        async def aclose(self):
            pass

    class Loop:
        def time(self):
            return clock[0] / 1000

        def call_later(self, *args):
            return SimpleNamespace(cancel=lambda: None)

    capture = _Capture(clock)
    recorder = call_media.Recorder(
        SimpleNamespace(AudioStream=Stream),
        Loop(),
        "",
        "",
        lambda who, pcm, start: capture.ingest("call", who, pcm, start),
        lambda who: capture.flush("call", who),
    )
    recorder.joined_at = 0

    async def replay():
        for schedule in schedules:
            await recorder._listen(schedule, "human:ana")

    asyncio.run(replay())
    return capture


def test_a_burst_of_frames_does_not_shorten_the_pause_that_parts_two_turns(monkeypatch):
    monkeypatch.setattr(call_voice, "TURN_END_MS", 1200)
    # 41 frames, 40 of them at 820 ms, then 1.46 s of nothing before the next speech arrives.
    capture = _record([[20] + [820] * 40, list(range(2300, 3300, 20))])
    assert [turn["question"]["text"] for turn in capture.gathered.gathering] == ["older", "newer"]


def test_quiet_frames_after_a_burst_do_not_move_the_last_voiced_moment():
    capture = _record([[20] + [820] * 40 + [(t, bytes(640)) for t in range(840, 1601, 20)]])
    assert capture.voiced["call"] == 820


def test_a_turn_still_in_its_pause_takes_no_write(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest", quiet_ms=600)  # quiet 0.6 s: the turn goes on
    assert voice._found(call["id"]).gathering

    def no_write(*args, **kwargs):
        raise AssertionError("a turn that may not be asked yet took the writer")

    with monkeypatch.context() as m:
        m.setattr(voice.store, "transaction", no_write)
        voice.ask_ready(call["id"])  # the ticker's ask, 4 times a second while they pause
    now[0] += call_voice.TURN_END_MS / 1000
    voice.ask_ready(call["id"])
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest"
