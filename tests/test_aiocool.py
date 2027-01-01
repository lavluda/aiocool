"""Hardware-free tests: curves, config validation, daemon control logic, hwmon sysfs handling,
socket round trip. Run: python3 -m unittest discover -s tests"""
import contextlib
import copy
import io
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from aiocool import cli, config, curve, daemon
from aiocool.backends import ChannelError, DeviceError, hwmon
from aiocool.backends.liquidctl_dev import LiquidctlDevice
from aiocool.client import ClientError, request
from aiocool.daemon import Daemon, serve

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "examples", "h100i-pro.toml")


def stop(srv):
    """Stop serving, as the end of the process does: on Linux, close() alone leaves the accept thread listening."""
    try:
        srv.shutdown(socket.SHUT_RDWR)
    except OSError:  # macOS refuses this on a listening socket, and does not need it
        pass
    srv.close()


class FakeDevice:
    def __init__(self, temps=None, rpms=None, hw_curve=True):
        self.temps, self.rpms, self.can_curve = temps or {}, rpms or {}, hw_curve
        self.calls, self.fail_read, self.bad_channels = [], False, set()
        self.handles = 0

    def open(self):
        self.handles += 1

    def close(self):
        self.handles -= 1

    def init(self, **kw):
        self.calls.append(("init", kw))

    def read(self):
        if self.fail_read:
            raise OSError("usb gone")
        return dict(self.temps), dict(self.rpms), {}

    def set_duty(self, ch, pct):
        if ch in self.bad_channels:
            raise ChannelError("%s refuses" % ch)
        self.calls.append(("duty", ch, pct))

    def set_auto(self, ch):
        if ch in self.bad_channels:
            raise ChannelError("%s refuses" % ch)
        self.calls.append(("auto", ch))

    def hw_curve(self, ch, pts):
        self.calls.append(("hw_curve", ch))
        return self.can_curve

    def last(self, kind):
        return [c for c in self.calls if c[0] == kind][-1]


def make_cfg(state_dir, path=EXAMPLE):
    cfg = config.load(path)
    cfg["state_file"] = os.path.join(state_dir, "state.json")
    return cfg


class CurveTest(unittest.TestCase):
    def test_interpolate_and_clamp(self):
        pts = curve.validate([[30, 30], [50, 100]])
        self.assertEqual(curve.duty_for(pts, 20), 30)
        self.assertEqual(curve.duty_for(pts, 40), 65)
        self.assertEqual(curve.duty_for(pts, 90), 100)

    def test_rejects_unsafe_curves(self):
        for bad in ([[30, 30]],                       # one point
                    [[30, 50], [40, 40], [50, 100]],  # slows down when hotter
                    [[30, 30], [30, 100]],            # duplicate temperature
                    [[30, 30], [40, 120]],            # duty > 100
                    [[0, 0], [200, 0]],               # never speeds up
                    [[30, 30], [99, 100]],            # full speed too late
                    [[float("nan"), 0], [50, 100]],   # NaN
                    [[30, 30], [float("inf"), 100]],
                    "x"):
            with self.assertRaises(ValueError, msg=bad):
                curve.validate(bad)

    def test_parse_roundtrip(self):
        pts = curve.parse("40:50, 30:30 55:100")
        self.assertEqual(curve.fmt(pts), "30:30 40:50 55:100")
        with self.assertRaises(ValueError):
            curve.parse("30 40")


class ConfigTest(unittest.TestCase):
    base = {"devices": {"aio": {"driver": "liquidctl"}, "cpu": {"driver": "hwmon", "chip": "k10temp"}},
            "profiles": {"p": {"fans": []}}}

    def parse_with(self, rule=None, **top):
        data = copy.deepcopy(self.base)
        data.update(top)
        if rule:
            data["profiles"]["p"]["fans"] = [rule]
        return config.parse(data)

    def test_example_loads(self):
        cfg = config.load(EXAMPLE)
        self.assertEqual(cfg["default_profile"], "normal")
        self.assertEqual(cfg["profiles"]["gaming"]["fans"][0]["duty"], 100)

    def test_rejects_rule_errors(self):
        good = [[30, 30], [50, 100]]
        for rule in ({"fan": "aio:fan"},                                  # no mode
                     {"fan": "aio:fan", "duty": 50, "auto": True},          # two modes
                     {"fan": "nope:fan", "duty": 50},                       # unknown device
                     {"fan": "aio:fan", "curve": good},                     # curve without sensor
                     {"fan": "aio:fan", "duty": 150},
                     {"fan": "aio:fan", "duty": True},
                     # on-device curve can only follow the cooler's own sensor
                     {"fan": "aio:fan", "sensor": "cpu:temp1", "curve": good, "hardware": True}):
            with self.assertRaises(config.ConfigError, msg=rule):
                self.parse_with(rule)

    def test_rejects_bad_globals(self):
        for top in ({"hysteresis": 200}, {"hysteresis": -1}, {"interval": "fast"}, {"interval": 0.1}):
            with self.assertRaises(config.ConfigError, msg=top):
                self.parse_with(**top)


class DaemonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.aio = FakeDevice({"liquid_temperature": 45.0}, {"fan_1_speed": 1200})
        self.cpu = FakeDevice({"temp1": 70.0})
        self.board = FakeDevice()
        self.d = self.daemon()

    def daemon(self):
        return Daemon(make_cfg(self.tmp.name), {"aio": self.aio, "cpu": self.cpu, "board": self.board})

    def tearDown(self):
        self.tmp.cleanup()

    def test_normal_profile_uses_on_device_curve(self):
        self.d.set_profile("normal")
        self.assertIn(("init", {"pump_mode": "balanced"}), self.aio.calls)
        self.assertEqual(self.aio.last("hw_curve"), ("hw_curve", "fan"))
        self.assertEqual(self.board.last("auto"), ("auto", "pwm6"))
        self.assertEqual(self.d.status()["rules"][0]["duty"], 55.0)  # 45°C on the curve

    def test_software_curve_fallback_and_hysteresis(self):
        self.aio.can_curve = False
        self.d.set_profile("normal")
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 55.0))
        n = len(self.aio.calls)
        self.aio.temps["liquid_temperature"] = 45.3   # +0.9 % duty: below hysteresis
        self.d.tick()
        self.assertEqual(len(self.aio.calls), n)
        self.aio.temps["liquid_temperature"] = 50.0
        self.d.tick()
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 70.0))
        self.assertFalse(self.d.status()["rules"][0]["hardware"])

    def test_offline_device_does_not_disable_on_device_curve(self):
        self.aio.fail_read = True
        self.d.set_profile("normal")      # aio goes offline during the first tick
        self.aio.fail_read = False
        self.d.tick()                     # back: the curve must go into the cooler, not software
        self.assertEqual(self.aio.last("hw_curve"), ("hw_curve", "fan"))
        self.assertNotIn("aio:fan", self.d.sw_fallback)

    def test_missing_sensor_goes_full_speed(self):
        self.aio.can_curve = False
        self.d.set_profile("normal")
        del self.aio.temps["liquid_temperature"]
        self.d.tick()
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 100.0))

    def test_gaming_then_back(self):
        self.d.set_profile("gaming")
        self.assertIn(("init", {"pump_mode": "performance"}), self.aio.calls)
        self.assertEqual(self.board.last("duty"), ("duty", "pwm6", 100.0))
        self.d.set_profile("normal")
        self.assertEqual(self.board.last("auto"), ("auto", "pwm6"))

    def test_device_loss_and_return(self):
        self.d.set_profile("gaming")
        self.aio.fail_read = True
        self.d.tick()
        self.assertFalse(self.d.status()["devices"]["aio"]["online"])
        self.aio.fail_read = False
        self.aio.calls.clear()
        self.d.tick()  # reconnects, re-inits, re-applies
        self.assertIn(("init", {"pump_mode": "performance"}), self.aio.calls)
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 100.0))

    def test_failing_status_read_drives_the_fan_to_full_speed(self):
        self.aio.can_curve = False
        self.aio.temps["liquid_temperature"] = 25.0
        self.d.set_profile("normal")
        self.assertLess(self.aio.last("duty")[2], 100)
        self.aio.fail_read = True
        self.aio.bad_channels.add("fan")  # the first attempt fails too
        self.cpu.temps["temp1"] = 71.0
        self.d.tick()
        self.assertEqual(self.d.temps["cpu:temp1"], 71.0)  # the other devices go on
        self.aio.bad_channels.clear()
        self.d.tick()
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 100.0))
        self.assertEqual(self.d.status()["rules"][0]["duty"], 100.0)
        self.assertLessEqual(self.aio.handles, 0)
        self.aio.fail_read = False
        self.d.tick()
        self.assertLess(self.aio.last("duty")[2], 100)  # back on the curve

    def test_fan_is_released_when_its_write_failed(self):
        self.board.set_duty = mock.Mock(side_effect=OSError("usb"))  # may have switched to manual mode first
        self.d.set_profile("gaming")
        self.board.calls.clear()
        self.d.shutdown()
        self.assertIn(("auto", "pwm6"), self.board.calls)

    def test_failing_init_drives_the_fan_to_full_speed(self):
        self.aio.init = mock.Mock(side_effect=OSError("usb"))
        self.d.set_profile("normal")
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 100.0))

    def test_bad_channel_fails_only_its_rule(self):
        self.board.bad_channels.add("pwm6")
        self.d.set_profile("gaming")
        st = self.d.status()
        self.assertTrue(st["devices"]["board"]["online"])
        self.assertIn("refuses", st["rules"][1]["error"])
        self.assertEqual(self.aio.last("duty"), ("duty", "fan", 100.0))
        n = len(self.board.calls)
        self.d.tick()  # no retry storm
        self.assertEqual(len(self.board.calls), n)

    def test_shutdown_releases_every_fan_even_if_one_fails(self):
        self.d.set_profile("gaming")
        self.board.bad_channels.add("pwm6")
        self.d.shutdown()
        self.assertEqual(self.aio.last("auto"), ("auto", "fan"))
        with self.assertRaises(ValueError):   # nothing may re-take the fans after shutdown
            self.d.set_profile("gaming")
        n = len(self.aio.calls)
        self.d.tick()
        self.assertEqual(len(self.aio.calls), n)

    def test_curve_edit_persists_by_fan(self):
        self.d.set_profile("normal")
        self.d.set_curve("normal", "aio:fan", [[30, 40], [50, 100]])
        d2 = self.daemon()
        self.assertEqual(d2._rule("normal", "aio:fan")["curve"], [(30.0, 40.0), (50.0, 100.0)])
        with self.assertRaises(ValueError):
            self.d.set_curve("normal", "board:pwm6", [[30, 40], [50, 100]])  # auto rule
        with self.assertRaises(ValueError):
            self.d.set_curve("normal", "aio:fan", [[0, 0], [200, 0]])        # unsafe
        with self.assertRaises(ValueError):
            self.d.set_profile("nope")

    def test_dropped_fan_is_released_once_its_device_returns(self):
        self.d.set_profile("gaming")
        self.d.cfg["profiles"]["normal"]["fans"].pop()  # normal no longer lists board:pwm6
        self.board.fail_read = True
        self.d.tick()
        self.d.set_profile("normal")                     # board is offline during the switch
        self.assertIn("board:pwm6", self.d.touched)
        self.board.fail_read = False
        self.d.tick()
        self.assertEqual(self.board.last("auto"), ("auto", "pwm6"))
        self.assertNotIn("board:pwm6", self.d.touched)

    def test_failed_init_closes_the_device(self):
        self.aio.init = mock.Mock(side_effect=ValueError("unknown pump mode"))
        self.d.set_profile("normal")
        self.d.tick()
        self.assertLessEqual(self.aio.handles, 0)

    def test_damaged_state_file_does_not_stop_the_daemon(self):
        for text in ("[]", "null", "{}", '{"curves": []}', "", "\0\0"):
            with open(os.path.join(self.tmp.name, "state.json"), "w") as f:
                f.write(text)
            self.assertEqual(self.daemon().edited, {}, msg=text)

    def test_curve_edit_reaches_the_fan_when_it_cannot_be_saved(self):
        self.d.set_profile("normal")
        self.aio.calls.clear()
        with mock.patch.object(self.d, "_save_state", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.d.set_curve("normal", "aio:fan", [[30, 40], [50, 100]])
        self.assertEqual(self.aio.calls, [("hw_curve", "fan")])

    def test_second_daemon_refuses_to_start(self):
        path = os.path.join(self.tmp.name, "s.sock")
        srv = serve(self.d, path, "no-such-group-aiocool")
        try:
            with self.assertRaises(RuntimeError):
                serve(self.d, path, "no-such-group-aiocool")
            self.assertIn("profile", request("status", path))
        finally:
            stop(srv)
        serve(self.d, path, "no-such-group-aiocool").close()  # a stale socket file is fine

    def test_history_keeps_recent_samples(self):
        self.d.set_profile("normal")
        for t in (46.0, 47.0):
            self.aio.temps["liquid_temperature"] = t
            self.d.tick()
        h = self.d.handle({"cmd": "history"})
        self.assertEqual(h["series"]["aio:liquid_temperature"][-2:], [46.0, 47.0])
        self.assertEqual(h["interval"], 2.0)

    def test_socket_roundtrip(self):
        path = os.path.join(self.tmp.name, "s.sock")
        srv = serve(self.d, path, "no-such-group-aiocool")
        try:
            self.d.set_profile("normal")
            self.assertEqual(request("status", path)["profile"], "normal")
            self.assertEqual(request("profile", path, name="gaming")["profile"], "gaming")
            for bad in ({"name": "bogus"},):
                with self.assertRaises(ClientError):
                    request("profile", path, **bad)
            with self.assertRaises(ClientError):
                request("set_curve", path, profile="normal", fan="aio:fan", curve=[["nan", 0], [50, 100]])
        finally:
            srv.close()


class HwmonTest(unittest.TestCase):
    """Fake sysfs tree: original pwm_enable must survive a daemon crash."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "hwmon")
        self.chip = os.path.join(self.root, "hwmon3")
        os.makedirs(self.chip)
        for f, v in (("name", "nct6687"), ("pwm1", "120"), ("pwm1_enable", "2"), ("fan1_input", "900"),
                     ("temp1_input", "41500"), ("temp1_label", "CPU")):
            with open(os.path.join(self.chip, f), "w") as fh:
                fh.write(v + "\n")
        self.old_root, hwmon.ROOT = hwmon.ROOT, self.root
        self.state = os.path.join(self.tmp.name, "state")
        lock = mock.patch.object(daemon, "LOCK_FILE", os.path.join(self.tmp.name, "lock"), create=True)
        lock.start()
        self.addCleanup(lock.stop)

    def tearDown(self):
        hwmon.ROOT = self.old_root
        self.tmp.cleanup()

    def val(self, f):
        with open(os.path.join(self.chip, f)) as fh:
            return fh.read().strip()

    def test_read_and_crash_safe_restore(self):
        dev = hwmon.HwmonDevice("board", "nct6687", state_dir=self.state)
        dev.open()
        temps, rpms, info = dev.read()
        self.assertEqual((temps["temp1"], rpms["fan1"], info["temp1_label"]), (41.5, 900, "CPU"))
        dev.set_duty("pwm1", 100)
        self.assertEqual((self.val("pwm1_enable"), self.val("pwm1")), ("1", "255"))
        # simulated crash: a fresh process must still restore the firmware mode (2), not manual
        dev2 = hwmon.HwmonDevice("board", "nct6687", state_dir=self.state)
        dev2.open()
        dev2.set_duty("pwm1", 50)
        dev2.set_auto("pwm1")
        self.assertEqual(self.val("pwm1_enable"), "2")

    def write(self, f, v):
        with open(os.path.join(self.chip, f), "w") as fh:
            fh.write(v + "\n")

    def cfg(self, fans):
        return config.parse({"devices": {"board": {"driver": "hwmon", "chip": "nct6687"}},
                            "profiles": {"p": {"fans": fans}},
                            "socket": os.path.join(self.tmp.name, "s.sock"), "socket_group": "no-such-group-aiocool",
                            "state_file": os.path.join(self.state, "state.json")})

    def test_fan_left_manual_by_a_crash_is_released(self):
        Daemon(self.cfg([{"fan": "board:pwm1", "duty": 20}])).tick()  # then killed
        self.assertEqual(self.val("pwm1_enable"), "1")
        Daemon(self.cfg([])).tick()
        self.assertEqual(self.val("pwm1_enable"), "2")

    def test_faulty_sensor_is_unreadable(self):
        curve_rule = {"fan": "board:pwm1", "sensor": "board:temp1", "curve": [[30, 20], [80, 100]]}
        self.write("temp1_input", "-128000")  # what many chips report for an open diode
        self.write("temp1_fault", "1")
        Daemon(self.cfg([curve_rule])).tick()
        self.assertEqual(self.val("pwm1"), "255")
        self.write("temp1_input", "30000")
        self.write("temp1_fault", "0")
        Daemon(self.cfg([curve_rule])).tick()
        self.assertEqual(self.val("pwm1"), "51")

    def test_header_io_error_does_not_block_the_others_and_is_retried(self):
        self.write("pwm2", "50")
        os.mkdir(os.path.join(self.chip, "pwm2_enable"))  # reading or writing it raises OSError
        d = Daemon(self.cfg([{"fan": "board:pwm2", "duty": 100}, {"fan": "board:pwm1", "duty": 100}]))
        d.tick()
        self.assertEqual(self.val("pwm1"), "255")
        self.assertTrue(d.status()["rules"][0]["error"])
        os.rmdir(os.path.join(self.chip, "pwm2_enable"))
        self.write("pwm2_enable", "2")
        d.tick()
        self.assertEqual(self.val("pwm2"), "255")

    def test_failed_speed_write_leaves_the_header_to_the_firmware(self):
        os.remove(os.path.join(self.chip, "pwm1"))
        os.mkdir(os.path.join(self.chip, "pwm1"))  # writing the speed raises OSError
        d = Daemon(self.cfg([{"fan": "board:pwm1", "duty": 20}]))
        d.tick()
        self.assertEqual(self.val("pwm1_enable"), "2")
        os.rmdir(os.path.join(self.chip, "pwm1"))
        self.write("pwm1", "120")
        d.tick()  # retried
        self.assertEqual((self.val("pwm1_enable"), self.val("pwm1")), ("1", "51"))

    def test_broken_config_leaves_the_fans_of_a_running_daemon_alone(self):
        good, typo = (os.path.join(self.tmp.name, n) for n in ("good.toml", "typo.toml"))
        other = os.path.join(self.tmp.name, "other")  # leftovers in a second state folder, same chip
        with open(good, "w") as f:
            f.write('state_file = "%s/state.json"\nsocket = "%s/s.sock"\n[devices.board]\ndriver = "hwmon"\n'
                    'chip = "nct6687"\n[[profiles.p.fans]]\nfan = "board:pwm1"\nduty = 20\n'
                    % (self.state, self.tmp.name))
        seen = []

        def second():
            try:
                end = time.monotonic() + 5
                while self.val("pwm1_enable") != "1" and time.monotonic() < end:
                    time.sleep(0.01)
                shutil.copytree(self.state, other)
                for state in (self.state, other):
                    with open(typo, "w") as f:
                        f.write('state_file = "%s/state.json"\nsocket = "%s/no.sock"\n[devices' % (state, state))
                    seen.append((daemon.main(["-c", typo]), self.val("pwm1_enable")))
            finally:
                os.kill(os.getpid(), signal.SIGHUP)

        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        t = threading.Timer(0.3, second)
        try:
            t.start()
            self.assertEqual(daemon.main(["-c", good]), 0)
        finally:
            t.join()
            for s, h in old.items():
                signal.signal(s, h)
        self.assertEqual(seen, [(2, "1"), (2, "1")])
        self.assertEqual(self.val("pwm1_enable"), "2")

        self.write("pwm1_enable", "1")
        with mock.patch.object(daemon, "LOCK_FILE", os.path.join(self.tmp.name, "missing", "lock"), create=True):
            daemon.main(["-c", typo])
        self.assertEqual(self.val("pwm1_enable"), "1", msg="released without knowing the lock")
        daemon.main(["-c", typo])  # the lock file is still there, but nobody holds it
        self.assertEqual(self.val("pwm1_enable"), "2")

    def test_broken_config_still_releases_fans_left_manual_by_a_crash(self):
        conf = os.path.join(self.tmp.name, "config.toml")
        cfg = self.cfg([{"fan": "board:pwm1", "duty": 20}])
        head = 'state_file = "%s"\nsocket = "%s"\n' % (cfg["state_file"], cfg["socket"])
        for broken in ("[devices", "profiles = 3\n[devices.a]\ndriver = 'hwmon'\n",
                       "[devices.a]\ndriver = 'typo'\n[profiles.p]\n"):
            with open(conf, "w") as f:
                f.write(head + broken)
            d = Daemon(cfg)
            d.tick()  # then killed
            self.assertEqual(self.val("pwm1_enable"), "1")
            srv = serve(d, cfg["socket"], "no-such-group-aiocool")
            try:
                self.assertEqual(daemon.main(["-c", conf]), 2)
                self.assertEqual(self.val("pwm1_enable"), "1", msg="taken from a running daemon")
            finally:
                stop(srv)
            self.assertEqual(daemon.main(["-c", conf]), 2)
            self.assertEqual(self.val("pwm1_enable"), "2", msg=broken)

    def test_damaged_state_file(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "hwmon-nct6687-0.json"), "w") as f:
            f.write("[]")
        hwmon.HwmonDevice("board", "nct6687", state_dir=self.state).open()

    def test_sighup_hands_the_fans_back(self):
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGHUP))
        try:
            with mock.patch.object(daemon, "load", return_value=self.cfg([{"fan": "board:pwm1", "duty": 20}])):
                timer.start()
                self.assertEqual(daemon.main([]), 0)
        finally:
            for s, h in old.items():
                signal.signal(s, h)
        self.assertEqual((self.val("pwm1"), self.val("pwm1_enable")), ("51", "2"))

    def test_detect_prints_a_loadable_config(self):
        for n, name in enumerate(("nvme", "nvme", "r8169_0_a00:00"), 4):  # two drives; ':' is not a TOML key
            os.makedirs(os.path.join(self.root, "hwmon%d" % n))
            with open(os.path.join(self.root, "hwmon%d" % n, "name"), "w") as f:
                f.write(name + "\n")
        lc = types.SimpleNamespace(find_liquidctl_devices=lambda: [
            types.SimpleNamespace(description="Corsair H100i"), types.SimpleNamespace(description="Corsair H100i")])
        out = io.StringIO()
        with mock.patch.dict(sys.modules, liquidctl=lc), contextlib.redirect_stdout(out):
            cli.detect()
        devs = config.parse(config.tomllib.loads(out.getvalue() + "[profiles.p]\n"))["devices"]
        self.assertEqual({n: d.get("index", 0) for n, d in devs.items()},
                         {"aio": 0, "aio1": 1, "nct6687": 0, "nvme": 0, "nvme1": 1, "r8169_0_a00_00": 0})

    def test_bad_channel_is_channel_error(self):
        dev = hwmon.HwmonDevice("board", "nct6687")
        dev.open()
        for ch in ("pwm9", "fan1"):
            with self.assertRaises(ChannelError):
                dev.set_duty(ch, 50)
        with self.assertRaises(DeviceError):
            hwmon.HwmonDevice("x", "no-such-chip").open()


class LiquidctlTest(unittest.TestCase):
    def test_curve_the_cooler_refuses_runs_in_software(self):
        err = types.SimpleNamespace(NotSupportedByDevice=type("A", (Exception,), {}),
                                    NotSupportedByDriver=type("B", (Exception,), {}))
        dev = LiquidctlDevice("aio")
        dev.dev = mock.Mock()
        dev.dev.set_speed_profile.side_effect = ValueError("too many PWM points (7), only 6 supported")
        with mock.patch.dict(sys.modules, {"liquidctl": mock.Mock(), "liquidctl.error": err}):
            self.assertFalse(dev.hw_curve("fan", [(30, 30), (50, 100)]))
            dev.set_auto("fan")  # safe hands-off state without an on-device curve
            dev.dev.set_fixed_speed.assert_called_with("fan", 100)
            dev.dev.set_fixed_speed.side_effect = ValueError("unknown channel")
            with self.assertRaises(ChannelError):
                dev.set_duty("nope", 50)


if __name__ == "__main__":
    unittest.main()
