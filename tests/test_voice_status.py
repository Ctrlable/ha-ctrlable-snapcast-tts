"""Voice status for screens: what is read from HA, and what gets pushed when.

Events are shaped like Home Assistant 2026.10's in-memory PipelineEvent (an
enum `type`, a `data` dict) and its WebSocket dict form; the content is the
Bedroom 2 run Pinecrest recorded on 2026-10-20.
"""
from __future__ import annotations

import asyncio
import enum
import pathlib
import sys
import types
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]
                       / "custom_components" / "ctrlable_snapcast_tts"))
import voice_status as vs  # noqa: E402

SAT = "assist_satellite.waveshare_1_85c_840034_assist_satellite"
OTHER = "assist_satellite.lva_dining_assist_satellite"


class EvType(str, enum.Enum):  # as homeassistant's PipelineEventType
    RUN_START = "run-start"
    STT_END = "stt-end"
    INTENT_PROGRESS = "intent-progress"
    INTENT_END = "intent-end"
    RUN_END = "run-end"


@dataclass
class Ev:
    type: EvType
    data: dict | None = None


@dataclass
class Run:
    timestamp: str
    events: list = field(default_factory=list)


def run_events(sat, heard="", answer="", end=False):
    ev = [Ev(EvType.RUN_START, {"pipeline": "01kr7f", "satellite_id": sat})]
    if heard:
        ev.append(Ev(EvType.STT_END, {"stt_output": {"text": " " + heard}}))
        ev.append(Ev(EvType.INTENT_PROGRESS, {"chat_log_delta": {"thinking_content": "The user is greeting"}}))
    if answer:
        ev.append(Ev(EvType.INTENT_PROGRESS, {"chat_log_delta": {"content": answer}}))
    if end:
        ev.append(Ev(EvType.INTENT_END, {"intent_output": {"response": {"speech": {"plain": {"speech": answer}}}}}))
        ev.append(Ev(EvType.RUN_END, None))
    return ev


def test_read_run_objects_and_dicts():
    assert vs.read_run(run_events(SAT, "Hey Maya", "Okay.", True), SAT) == (True, "Hey Maya", "Okay.")
    # Streaming: the answer so far, never the thinking.
    assert vs.read_run(run_events(SAT, "Hey Maya", "Ok"), SAT) == (True, "Hey Maya", "Ok")
    assert vs.read_run(run_events(OTHER, "x", "y", True), SAT)[0] is False
    as_dicts = [{"type": e.type.value, "data": e.data} for e in run_events(SAT, "Hi", "Hello.", True)]
    assert vs.read_run(as_dicts, SAT) == (True, "Hi", "Hello.")


def test_latest_text_picks_this_satellites_newest_since_the_wake():
    debug = {
        "claude": {"a": Run("2026-10-20T12:50:00+00:00", run_events(SAT, "old", "old answer", True)),
                   "b": Run("2026-10-20T12:57:01+00:00", run_events(OTHER, "dining", "no", True))},
        "local": {"c": Run("2026-10-20T12:57:00+00:00", run_events(SAT, "Turn off the lights", ""))},
    }
    assert vs.latest_text(debug, SAT, "2026-10-20T12:56:55+00:00") == ("Turn off the lights", "")
    assert vs.latest_text(debug, SAT, "2026-10-20T12:58:00+00:00") is None
    assert vs.latest_text({}, SAT, "") is None


def test_follower_pushes_each_change_once_and_stops_after_idle():
    async def scenario():
        t = [100.0]
        wall = datetime(2026, 10, 20, 12, 57, 0, tzinfo=UTC)
        sent: list[dict] = []
        record: dict = {}

        def read(sat, since):
            assert sat == SAT and since == (wall - timedelta(seconds=vs.RUN_LEAD_S)).isoformat()
            return record.get("text")

        async def send(status):
            sent.append(status)

        async def sleep(dt):
            t[0] += dt
            await asyncio.sleep(0)

        f = vs.Follower(SAT, ["waveshare-185c-840034", "waveshare-1.85c-840034"], send, read,
                        clock=lambda: t[0], wall=lambda: wall, sleep=sleep)
        task = f.on_state("listening")
        assert task is not None
        await asyncio.sleep(0)
        assert sent == [{"satellite_ids": ["waveshare-185c-840034", "waveshare-1.85c-840034"],
                         "phase": "listening", "heard": "", "answer": ""}]
        for _ in range(3):
            await asyncio.sleep(0)
        assert len(sent) == 1, "nothing new: nothing sent"

        f.on_state("processing")
        record["text"] = ("Turn off the lights", "")
        for _ in range(3):
            await asyncio.sleep(0)
        assert sent[-1]["phase"] == "processing" and sent[-1]["heard"] == "Turn off the lights"
        n = len(sent)

        assert f.on_state("responding") is None, "one task per conversation"
        f.on_state("idle")
        for _ in range(3):
            await asyncio.sleep(0)
        assert sent[-1]["phase"] == "idle"
        record["text"] = ("Turn off the lights", "Lights are off.")
        await asyncio.wait_for(task, 1)
        assert sent[-1] == {"satellite_ids": f.candidates, "phase": "idle",
                            "heard": "Turn off the lights", "answer": "Lights are off."}
        assert len(sent) == n + 2, f"responding was overtaken by idle; then the answer: {sent[n:]}"
        assert t[0] >= 100 + vs.FOLLOW_AFTER_S

    asyncio.run(scenario())


def test_a_new_wake_during_the_follow_up_starts_clean():
    async def scenario():
        t = [0.0]
        sent: list[dict] = []
        record = {"text": ("first", "First answer.")}

        async def send(status):
            sent.append(status)

        async def sleep(dt):
            t[0] += dt
            await asyncio.sleep(0)

        f = vs.Follower(SAT, ["n"], send, lambda s, since: record["text"], clock=lambda: t[0], sleep=sleep)
        task = f.on_state("listening")
        await asyncio.sleep(0)
        f.on_state("idle")
        await asyncio.sleep(0)
        record["text"] = None  # the new run is not there yet
        assert f.on_state("listening") is None  # the running task carries on
        for _ in range(4):
            await asyncio.sleep(0)
        assert sent[-1]["phase"] == "listening" and sent[-1]["heard"] == "" and sent[-1]["answer"] == ""
        f.on_state("idle")
        t[0] += 10
        await asyncio.wait_for(task, 1)

    asyncio.run(scenario())


def test_a_failing_reader_still_sends_the_phase():
    async def scenario():
        sent = []

        def read(s, since):
            raise KeyError("pipeline_debug moved")

        async def send(status):
            sent.append(status["phase"])

        f = vs.Follower(SAT, ["n"], send, read, sleep=lambda dt: asyncio.sleep(0))
        f.on_state("processing")
        await asyncio.sleep(0)
        assert sent == ["processing"]
        f._until = 0
        f.on_state("idle")
        f._until = 0
        for _ in range(3):
            await asyncio.sleep(0)
        assert sent == ["processing", "idle"]

    asyncio.run(scenario())


if __name__ == "__main__":
    import inspect
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
            except AssertionError as e:
                fails += 1
                print("FAIL", name, e)
    print(f"{fails} failed" if fails else "all passed")
    sys.exit(1 if fails else 0)
