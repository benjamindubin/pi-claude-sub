"""Holders: a Pi that may own the endpoint keeps it running while its process is alive, and the owner check, which
also tells a holder's end, reads process start times the same way in every time zone. Shared core."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
from collections.abc import Callable

from tests.core.support import ENV_PREFIX, ROOT, TOOLS, Endpoint, bound, user
from tests.core.temp_folders import temp_folder

sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import provider_core

WATCH = {f"{ENV_PREFIX}_OWNER_WATCH_SECONDS": "0.3"}


def zone_offset(zone: str | None) -> str:
    """The UTC offset `date` prints now for `zone`, or for the system's own zone when `zone` is None."""
    environment = {"PATH": "/usr/bin:/bin"}
    if zone is not None:
        environment["TZ"] = zone
    return subprocess.run(["/bin/date", "+%z"], capture_output=True, text=True, env=environment, check=True).stdout


def zones_apart(count: int) -> list[str]:
    """`count` time zones whose offsets now differ from each other's and from the system zone's."""
    taken = {zone_offset(None)}
    chosen: list[str] = []
    for zone in ("Asia/Kathmandu", "Pacific/Chatham", "America/St_Johns", "UTC", "Asia/Tokyo"):
        offset = zone_offset(zone)
        if offset not in taken:
            taken.add(offset)
            chosen.append(zone)
        if len(chosen) == count:
            return chosen
    raise AssertionError("no time zones apart from the system's")


def stop(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        child.kill()
    child.wait()
    if child.stdout is not None:
        child.stdout.close()


def pi_process(case: unittest.TestCase, zone: str | None = None) -> tuple[subprocess.Popen[str], str]:
    """A stand-in for a Pi process, in time zone `zone` when one is given, and its `x-pi-process` value as Pi forms
    it: the process id and the start, in seconds since the epoch, that the process itself reports."""
    environment = {**os.environ}
    if zone is not None:
        environment["TZ"] = zone
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; print(int(time.time()), flush=True); time.sleep(300)"],
        stdout=subprocess.PIPE,
        text=True,
        env=environment,
    )
    case.addCleanup(stop, child)
    assert child.stdout is not None
    return child, f"{child.pid}:{int(child.stdout.readline())}"


def owner(value: str) -> tuple[int, int]:
    found = provider_core.pi_owner({"x-pi-process": value})
    assert found is not None
    return found


class TimeZoneTest(unittest.TestCase):
    def test_a_pi_in_another_time_zone_than_the_endpoint_keeps_its_session(self) -> None:
        # The endpoint, the Pi and the system each in a time zone of its own: the owner check still finds the Pi
        # alive, at every check.
        endpoint_zone, pi_zone = zones_apart(2)
        pi, process = pi_process(self, pi_zone)
        with Endpoint(env={**WATCH, "TZ": endpoint_zone}) as endpoint:
            headers = bound("c1", 1, **{"x-pi-process": process})
            endpoint.messages([user("CMD:TOOL bash {}")], tools=TOOLS, headers=headers)
            time.sleep(1.5)
            self.assertEqual(len(endpoint.status()["sessions"]), 1, "the live Pi keeps its session")
            self.assertEqual([r["outcome"] for r in endpoint.receipts() if r.get("outcome") == "owner-gone"], [])
            stop(pi)
            self.assertTrue(endpoint.wait_for(lambda: not endpoint.status()["sessions"], timeout=10))

    def test_the_owner_check_reads_the_same_start_in_every_time_zone(self) -> None:
        pi, process = pi_process(self)
        script = (
            f"import sys; sys.path.insert(0, {str(ROOT / 'endpoint' / 'core')!r}); import provider_core; "
            f"print(provider_core.owner_alive(({pi.pid}, {process.split(':')[1]})))"
        )
        for zone in zones_apart(2):
            out = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                env={**os.environ, "TZ": zone, "PYTHONDONTWRITEBYTECODE": "1"},
                check=True,
            ).stdout
            self.assertEqual(out.strip(), "True", f"an endpoint in {zone}")


class HoldTest(unittest.TestCase):
    def test_a_held_endpoint_outlasts_the_idle_time_and_exits_after_it_once_its_pi_has_ended(self) -> None:
        # The idle time is 1 s here, the owner check every 0.3 s.
        pi, process = pi_process(self)
        with Endpoint(exit_idle=1, env=WATCH) as endpoint:
            instance = endpoint.status()["instance"]
            status, answer = endpoint.post("/v1/hold", {"holders": [process]})
            self.assertEqual((status, answer), (200, {"holders": [pi.pid], "recorded": True, "instance": instance}))
            time.sleep(2.5)
            self.assertIsNone(endpoint.proc.poll(), "the endpoint outlasts the idle time while its holder lives")
            self.assertEqual(endpoint.status()["holders"], [pi.pid])
            stop(pi)
            self.assertEqual(endpoint.proc.wait(15), 0)
            log = (endpoint.root / "endpoint.log").read_text()
            self.assertIn(f"the holding Pi process(es) [{pi.pid}] have ended", log)
            self.assertIn("no holder, session or request for 1 s; exiting", log)

    def test_a_hold_names_live_pi_processes_only(self) -> None:
        pi, process = pi_process(self)
        stop(pi)
        with Endpoint() as endpoint:
            instance = endpoint.status()["instance"]
            self.assertEqual(
                endpoint.post("/v1/hold", {"holders": [process]}),
                (200, {"holders": [], "recorded": True, "instance": instance}),
            )
            for body in ({}, {"holders": "1:2"}, {"holders": ["x"]}):
                self.assertEqual(endpoint.post("/v1/hold", body)[0], 400, body)
            self.assertEqual(endpoint.status()["holders"], [])

    def test_the_endpoint_that_replaces_another_keeps_the_holds_of_the_pi_processes_still_open(self) -> None:
        folder = temp_folder(self, "bc-holders-")
        state = folder / "state"
        open_pi, open_process = pi_process(self)
        quit_pi, quit_process = pi_process(self)
        with Endpoint(state=state) as old:
            instance = old.status()["instance"]
            old.post("/v1/hold", {"holders": [open_process, quit_process]})
            stop(quit_pi)
            # A held tool keeps the endpoint answering until the test has checked the refusal.
            first = old.messages([user("CMD:TOOL bash {}")], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            self.assertTrue(old.post("/v1/drain", {"protocol": 999})[1]["draining"])
            _other, other_process = pi_process(self)
            self.assertEqual(
                old.post("/v1/hold", {"holders": [other_process]}),
                (409, {"holders": [], "draining": True, "instance": instance}),
            )
            old.post("/v1/conversation/cancel", {"conversation": "c1", "generation": 1, "reason": "abort"})
            self.assertEqual(old.proc.wait(20), 0)
        with Endpoint(state=state) as new:
            self.assertEqual(new.status()["holders"], [open_pi.pid], "the open Pi still holds; the one that quit not")
            recorded = json.loads((state / "holders.json").read_text())
            self.assertEqual(recorded, {"holders": [open_process]})


class HoldersFileTest(unittest.TestCase):
    """`holders.json` always names the latest set of holders, however the writes of concurrent changes finish. Each
    test holds the first write of the file open, lets the second change run, then lets the first write finish."""

    def setUp(self) -> None:
        folder = temp_folder(self, "bc-holders-file-")
        self.provider = provider_core.Provider(folder / "state", folder / "s", 600, [], fixture_mode=True)
        self.reached = threading.Event()
        self.release = threading.Event()
        # Counting starts in race(): until then no write is held.
        self.writes = 1
        real_replace = os.replace
        target = str(self.provider.holders_file())

        def replace(source: str, destination: str | os.PathLike[str]) -> None:
            # Hold the first replacement of the holders file open until the test releases it.
            if str(destination) == target:
                self.writes += 1
                if self.writes == 1:
                    self.reached.set()
                    self.release.wait(10)
            real_replace(source, destination)

        # provider_core calls os.replace through the os module, so the patch reaches its writes.
        patcher = unittest.mock.patch.object(os, "replace", replace)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.release.set)

    def race(self, first: Callable[[], object], second: Callable[[], object]) -> None:
        """Run `first` until its write is held open, run `second` (it may finish or wait for the first write), then
        let the first write finish and wait for both."""
        self.reached.clear()
        self.release.clear()
        self.writes = 0
        one = threading.Thread(target=first, daemon=True)
        one.start()
        self.assertTrue(self.reached.wait(10), "the first change writes the holders file")
        two = threading.Thread(target=second, daemon=True)
        two.start()
        two.join(1)
        self.release.set()
        one.join(10)
        two.join(10)
        self.assertFalse(one.is_alive() or two.is_alive())

    def recorded(self) -> object:
        return json.loads(self.provider.holders_file().read_text(encoding="utf-8"))

    def test_two_concurrent_holds_leave_both_holders_in_the_file(self) -> None:
        _a, a = pi_process(self)
        _b, b = pi_process(self)
        self.race(lambda: self.provider.hold({owner(a)}), lambda: self.provider.hold({owner(b)}))
        self.assertEqual(self.recorded(), {"holders": sorted([a, b])})

    def check_drop_racing_hold(self, drop_first: bool) -> None:
        _live, live_process = pi_process(self)
        ended, ended_process = pi_process(self)
        _new, new_process = pi_process(self)
        self.provider.hold({owner(live_process), owner(ended_process)})
        stop(ended)

        def add() -> None:
            self.provider.hold({owner(new_process)})

        drop = self.provider.check_owners
        if drop_first:
            self.race(drop, add)
        else:
            self.race(add, drop)
        self.assertEqual(self.recorded(), {"holders": sorted([live_process, new_process])})

    def test_a_dropped_holder_whose_write_finishes_last_leaves_the_latest_set_in_the_file(self) -> None:
        self.check_drop_racing_hold(drop_first=True)

    def test_a_hold_whose_write_finishes_last_leaves_the_latest_set_in_the_file(self) -> None:
        self.check_drop_racing_hold(drop_first=False)

    def test_once_a_drain_returns_the_draining_endpoint_writes_no_more(self) -> None:
        # The endpoint that replaces a draining one records holds of its own. A write the draining endpoint began
        # before the drain must not land after the drain has answered and overwrite them.
        _a, a = pi_process(self)
        replacing = {"holders": ["1:1"]}

        def drain_then_replace() -> None:
            self.provider.drain(999)
            self.provider.holders_file().write_text(json.dumps(replacing), encoding="utf-8")

        self.race(lambda: self.provider.hold({owner(a)}), drain_then_replace)
        self.assertEqual(self.recorded(), replacing)


class UnrecordedHoldTest(unittest.TestCase):
    """A hold is acknowledged as held only when it is in memory and in `holders.json`. A hold whose write failed
    keeps the endpoint running, is answered as not recorded, and the file is written again by the next hold or the
    next owner check."""

    def setUp(self) -> None:
        folder = temp_folder(self, "bc-unrecorded-")
        self.provider = provider_core.Provider(folder / "state", folder / "s", 600, [], fixture_mode=True)
        self.failures = 1
        real_replace = os.replace
        target = str(self.provider.holders_file())

        def replace(source: str, destination: str | os.PathLike[str]) -> None:
            # The first replacement of the holders file fails, as on a full disk; the rest succeed.
            if str(destination) == target and self.failures > 0:
                self.failures -= 1
                os.unlink(source)
                raise OSError(28, "No space left on device")
            real_replace(source, destination)

        patcher = unittest.mock.patch.object(os, "replace", replace)
        patcher.start()
        self.addCleanup(patcher.stop)

    def recorded(self) -> object:
        return json.loads(self.provider.holders_file().read_text(encoding="utf-8"))

    def test_a_hold_not_written_is_answered_as_not_recorded_and_the_owner_check_writes_it(self) -> None:
        pi, process = pi_process(self)
        self.assertEqual(self.provider.hold({owner(process)}), ("not-recorded", [pi.pid]))
        self.assertEqual(self.provider.status()["holders"], [pi.pid], "the endpoint keeps running for it")
        self.assertFalse(self.provider.holders_file().exists())
        self.provider.check_owners()
        self.assertEqual(self.recorded(), {"holders": [process]})

    def test_a_hold_not_written_is_written_by_the_next_hold_of_the_same_process(self) -> None:
        pi, process = pi_process(self)
        self.assertEqual(self.provider.hold({owner(process)}), ("not-recorded", [pi.pid]))
        self.assertEqual(self.provider.hold({owner(process)}), ("held", [pi.pid]))
        self.assertEqual(self.recorded(), {"holders": [process]})

    def test_the_http_answer_to_a_hold_not_written(self) -> None:
        # Through the endpoint itself: 202 and "recorded": false, then 200 and "recorded": true once written.
        pi, process = pi_process(self)
        folder = temp_folder(self, "bc-unrecorded-http-")
        state = folder / "state"
        state.mkdir()
        (state / "holders.json").mkdir()  # a folder in the file's place: every write of it fails
        with Endpoint(state=state) as endpoint:
            instance = endpoint.status()["instance"]
            self.assertEqual(
                endpoint.post("/v1/hold", {"holders": [process]}),
                (202, {"holders": [pi.pid], "recorded": False, "instance": instance}),
            )
            self.assertEqual(endpoint.status()["holders"], [pi.pid])
            (state / "holders.json").rmdir()
            self.assertEqual(
                endpoint.post("/v1/hold", {"holders": [process]}),
                (200, {"holders": [pi.pid], "recorded": True, "instance": instance}),
            )
            self.assertEqual(json.loads((state / "holders.json").read_text()), {"holders": [process]})


class DrainDuringHoldTest(unittest.TestCase):
    def test_a_drain_between_the_liveness_check_and_the_registration_refuses_the_hold(self) -> None:
        folder = temp_folder(self, "bc-drain-hold-")
        provider = provider_core.Provider(folder / "state", folder / "s", 600, [], fixture_mode=True)
        _pi, process = pi_process(self)
        checking = threading.Event()
        release = threading.Event()
        real_alive = provider_core.owner_alive
        writes: list[str] = []
        real_replace = os.replace

        def alive(found: tuple[int, int]) -> bool:
            # Hold the hold's liveness check open until the test has drained the endpoint.
            checking.set()
            release.wait(10)
            return real_alive(found)

        def replace(source: str, destination: str | os.PathLike[str]) -> None:
            writes.append(str(destination))
            real_replace(source, destination)

        for patcher in (
            unittest.mock.patch.object(provider_core, "owner_alive", alive),
            unittest.mock.patch.object(os, "replace", replace),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        answers: list[object] = []
        thread = threading.Thread(target=lambda: answers.append(provider.hold({owner(process)})), daemon=True)
        thread.start()
        self.assertTrue(checking.wait(10))
        self.assertTrue(provider.drain(999))
        release.set()
        thread.join(10)
        self.assertEqual(answers, [("draining", [])])
        self.assertEqual(provider.status()["holders"], [])
        self.assertEqual(writes, [], "nothing is written after the drain")


class Server:
    """Stands in for the HTTP server: records the shutdown exit_when_idle asks for."""

    def __init__(self) -> None:
        self.down = threading.Event()

    def shutdown(self) -> None:
        self.down.set()


class IdleExitTest(unittest.TestCase):
    """exit_when_idle with an idle clock the test moves, so 600 s pass at once."""

    IDLE = 600.0

    def setUp(self) -> None:
        folder = temp_folder(self, "bc-idle-")
        self.provider = provider_core.Provider(folder / "state", folder / "s", self.IDLE, [], fixture_mode=True)
        self.server = Server()
        self.now = 1000.0
        thread = threading.Thread(
            target=provider_core.exit_when_idle,
            args=(self.provider, self.server, self.IDLE, lambda: self.now),
            daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.provider.stopping.set)
        self.settle()

    def settle(self) -> None:
        """Let exit_when_idle look again (it looks every 0.25 s)."""
        time.sleep(0.6)

    def advance(self, seconds: float) -> bool:
        """Move the idle clock on by `seconds`; whether the endpoint has then asked to shut down."""
        self.now += seconds
        self.settle()
        return self.server.down.is_set()

    def test_with_no_holder_the_endpoint_exits_after_the_idle_time(self) -> None:
        self.assertFalse(self.advance(599))
        self.assertTrue(self.advance(2))

    def test_a_delegated_run_601_s_after_the_last_request_still_finds_a_held_endpoint(self) -> None:
        _pi, process = pi_process(self)
        self.assertNotEqual(self.provider.hold({owner(process)})[1], [])
        self.settle()
        self.assertFalse(self.advance(601))
        self.assertFalse(self.advance(6000))

    def test_after_its_holder_ends_the_endpoint_exits_after_the_idle_time_and_not_before(self) -> None:
        pi, process = pi_process(self)
        self.provider.hold({owner(process)})
        self.settle()
        self.assertFalse(self.advance(3600))
        stop(pi)
        self.provider.check_owners()
        self.assertEqual(self.provider.status()["holders"], [])
        self.assertFalse(self.advance(599))
        self.assertTrue(self.advance(2))

    def test_with_two_holders_the_endpoint_stays_until_the_last_has_ended_then_the_idle_time(self) -> None:
        first, first_process = pi_process(self)
        second, second_process = pi_process(self)
        self.provider.hold({owner(first_process)})
        self.provider.hold({owner(second_process)})
        self.settle()
        stop(first)
        self.provider.check_owners()
        self.assertEqual(self.provider.status()["holders"], [second.pid])
        self.assertFalse(self.advance(1000))
        stop(second)
        self.provider.check_owners()
        self.assertFalse(self.advance(599))
        self.assertTrue(self.advance(2))

    def test_a_draining_endpoint_ignores_its_holders(self) -> None:
        _pi, process = pi_process(self)
        self.provider.hold({owner(process)})
        self.provider.drain(999)
        self.settle()
        self.assertTrue(self.server.down.is_set())


if __name__ == "__main__":
    unittest.main()
