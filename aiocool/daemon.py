"""aiocoold: the root daemon. Owns the hardware, runs fan curves, serves a local JSON socket.

Safety rules:
- every accepted curve reaches 100 % by curve.FULL_SPEED_BY °C
- a curve whose sensor cannot be read drives its fan to 100 %
- a device that fails gets its fans set to 100 % if it still takes commands, and is retried every
  tick; its fans are re-applied when it returns
- a channel that refuses a command fails only its own rule, never the device's other fans
- on exit (SIGTERM/SIGINT/SIGHUP/crash) every channel aiocool touched is handed back:
  hwmon -> the original firmware mode (remembered on disk), AIO -> a safe curve in the cooler
"""
import argparse
import collections
import fcntl
import grp
import json
import logging
import os
import signal
import socket
import threading

from . import DEFAULT_CONFIG, __version__
from .backends import ChannelError, hwmon, make
from .config import load, state_and_socket
from .curve import duty_for, validate

log = logging.getLogger("aiocoold")
LOCK_FILE = "/var/run/aiocoold.lock"  # one for every config: two configs can name the same chip
MAX_CLIENTS = 8
HISTORY = 150  # samples per sensor kept for clients (5 min at the default 2 s interval)


class Daemon:
    def __init__(self, cfg, devices=None):
        self.cfg = cfg
        state_dir = os.path.dirname(cfg["state_file"])
        self.devices = devices if devices is not None else \
            {n: make(n, s, state_dir) for n, s in cfg["devices"].items()}
        self.online = {}        # device name -> bool
        self.lock = threading.RLock()
        self.closed = False
        self.temps, self.rpms, self.info = {}, {}, {}
        self.duty = {}          # fan ref -> last duty applied (None = handed to hardware/firmware)
        self.touched = set()    # fan refs aiocool changed, to hand back on exit
        self.sw_fallback = set()  # fan refs whose device turned out not to support on-device curves
        self.errors = {}
        self.edited = {}        # "profile|fan" -> curve changed through the API (persisted)
        self.history = collections.defaultdict(lambda: collections.deque(maxlen=HISTORY))
        self._load_state()
        self.profile = cfg["default_profile"]  # gaming etc. never survives a restart

    # ---- persistent curve edits -------------------------------------------------------------
    def _rule(self, profile, fan):
        for r in self.cfg["profiles"].get(profile, {}).get("fans", []):
            if r["fan"] == fan:
                return r

    def _load_state(self):
        try:
            with open(self.cfg["state_file"]) as f:
                curves = json.load(f)["curves"].items()
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:  # damaged: use the config's curves
            log.warning("ignoring %s: %s", self.cfg["state_file"], e)
            return
        for key, pts in curves:
            profile, _, fan = key.partition("|")
            rule = self._rule(profile, fan)
            try:
                if not rule or rule["mode"] != "curve":
                    raise ValueError("rule no longer exists")
                rule["curve"] = validate(pts)
                self.edited[key] = rule["curve"]
            except ValueError as e:
                log.warning("ignoring saved curve %s: %s", key, e)

    def _save_state(self):
        path = self.cfg["state_file"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump({"curves": self.edited}, f)
        os.replace(path + ".tmp", path)

    # ---- hardware ---------------------------------------------------------------------------
    def _ensure_open(self, name):
        if self.online.get(name):
            return True
        dev = self.devices[name]
        opened = False
        try:
            dev.open()
            opened = True
            dev.init(**self.cfg["profiles"][self.profile]["init"].get(name, {}))
        except Exception as e:  # any driver/USB error: keep running, retry next tick
            if self.errors.get(name) != str(e):
                log.error("device %s unavailable: %s", name, e)
            self.errors[name] = str(e)
            self.online[name] = False
            if opened:
                self._full_speed(name)
            try:
                dev.close()  # opened but failed to init: don't leak a handle on every retry
            except Exception:
                pass
            return False
        log.info("device %s online: %s", name, getattr(dev, "description", ""))
        self.errors.pop(name, None)
        self.online[name] = True
        # channels a crashed run left in manual mode are ours to hand back
        self.touched.update("%s:%s" % (name, ch) for ch in getattr(dev, "saved", ()))
        for f in list(self.duty):  # force re-apply of this device's fans
            if f.startswith(name + ":"):
                del self.duty[f]
        return True

    def _full_speed(self, name):
        """The device is failing, so its rules can't run: don't leave its fans at their last speed."""
        rules = self.cfg["profiles"][self.profile]["fans"]
        for fan in self.touched | {r["fan"] for r in rules if r["mode"] != "auto"}:
            d, _, ch = fan.partition(":")
            if d != name:
                continue
            self.touched.add(fan)
            try:
                self.devices[name].set_duty(ch, 100.0)
                self.duty[fan] = 100.0
            except Exception as e:  # tried again next tick
                log.error("could not set %s to 100%%: %s", fan, e)

    def _fail(self, name, e):
        log.error("device %s error: %s", name, e)
        self.errors[name] = str(e)
        self.online[name] = False
        self._full_speed(name)
        try:
            self.devices[name].close()
        except Exception:
            pass

    def _apply(self, rule, duty):
        """duty None = hand to hardware (auto / on-device curve).
        Returns True (applied), False (failed) or 'unsupported' (no on-device curve)."""
        name, ch, fan = rule["device"], rule["channel"], rule["fan"]
        if not self.online.get(name):
            return False
        dev = self.devices[name]
        try:
            if rule["mode"] == "auto":
                dev.set_auto(ch)
                self.touched.discard(fan)
            elif duty is None:
                self.touched.add(fan)  # before the write: it can fail halfway, in manual mode
                if not dev.hw_curve(ch, rule["curve"]):
                    return "unsupported"
            else:
                self.touched.add(fan)
                dev.set_duty(ch, duty)
        except ChannelError as e:
            if self.errors.get(fan) != str(e):
                log.error("%s: %s", fan, e)
            self.errors[fan] = str(e)
            if isinstance(e.__cause__, OSError):
                self.duty.pop(fan, None)  # I/O error: may be transient, retry next tick
            else:
                self.duty[fan] = duty  # don't hammer a channel that refuses; retried on profile change
            return False
        except Exception as e:
            self._fail(name, e)
            return False
        self.errors.pop(fan, None)
        self.duty[fan] = duty
        return True

    def tick(self):
        with self.lock:
            if self.closed:
                return
            temps, rpms, info = {}, {}, {}
            for name, dev in self.devices.items():
                if not self._ensure_open(name):
                    continue
                try:
                    t, r, i = dev.read()
                except Exception as e:
                    self._fail(name, e)
                    continue
                temps.update({"%s:%s" % (name, k): v for k, v in t.items()})
                rpms.update({"%s:%s" % (name, k): v for k, v in r.items()})
                info.update({"%s:%s" % (name, k): v for k, v in i.items()})
            self.temps, self.rpms, self.info = temps, rpms, info
            for k, v in list(temps.items()) + list(rpms.items()):
                self.history[k].append(v)
            rules = self.cfg["profiles"][self.profile]["fans"]
            for fan in self.touched - {r["fan"] for r in rules} - set(self.duty):  # not managed by this profile
                d, _, ch = fan.partition(":")
                self._apply({"fan": fan, "device": d, "channel": ch, "mode": "auto"}, None)
            for rule in rules:
                self._run_rule(rule)

    def _run_rule(self, rule):
        fan, last = rule["fan"], self.duty.get(rule["fan"], "unset")
        if rule["mode"] == "auto":
            if last == "unset":
                self._apply(rule, None)
            return
        if rule["mode"] == "duty":
            if last != rule["duty"]:
                self._apply(rule, rule["duty"])
            return
        if rule.get("hardware") and fan not in self.sw_fallback:
            if last is None:
                return  # curve already lives in the device
            res = self._apply(rule, None)
            if res != "unsupported":
                return  # applied, or device/channel failed: retried next tick / on reconnect
            self.sw_fallback.add(fan)
            log.warning("%s: no on-device curve support, running it in software", fan)
        t = self.temps.get(rule["sensor"])
        target = 100.0 if t is None else round(duty_for(rule["curve"], t), 1)
        if t is None and last != 100.0:
            log.error("%s: sensor %s unreadable -> 100%%", fan, rule["sensor"])
        if last in ("unset", None) or abs(target - last) >= self.cfg["hysteresis"] or (target == 100 and last != 100):
            self._apply(rule, target)

    # ---- commands (socket / CLI) ------------------------------------------------------------
    def set_profile(self, name):
        with self.lock:
            if self.closed:
                raise ValueError("daemon is shutting down")
            if name not in self.cfg["profiles"]:
                raise ValueError("no profile %r (have: %s)" % (name, ", ".join(self.cfg["profiles"])))
            self.profile = name
            prof = self.cfg["profiles"][name]
            for dev, kw in prof["init"].items():
                if self._ensure_open(dev):
                    try:
                        self.devices[dev].init(**kw)
                    except Exception as e:
                        self._fail(dev, e)
            self.duty.clear()
            self.sw_fallback.clear()  # this profile's curve may fit in the device
            log.info("profile -> %s", name)
            self.tick()

    def set_curve(self, profile, fan, points):
        with self.lock:
            if self.closed:
                raise ValueError("daemon is shutting down")
            rule = self._rule(profile, fan)
            if not rule:
                raise ValueError("no fan %r in profile %r" % (fan, profile))
            if rule["mode"] != "curve":
                raise ValueError("%s is not a curve rule" % fan)
            rule["curve"] = validate(points)
            self.edited["%s|%s" % (profile, fan)] = rule["curve"]
            if profile == self.profile:
                self.duty.pop(fan, None)
                self.sw_fallback.discard(fan)
            self.tick()
            self._save_state()  # last: a full disk must not keep the curve from the fan

    def status(self):
        with self.lock:
            rules = []
            for r in self.cfg["profiles"][self.profile]["fans"]:
                d = self.duty.get(r["fan"])
                rule = {"fan": r["fan"], "mode": r["mode"], "duty": d, "error": self.errors.get(r["fan"])}
                if r["mode"] == "curve":
                    t = self.temps.get(r["sensor"])
                    on_dev = bool(r.get("hardware")) and r["fan"] not in self.sw_fallback and d is None
                    rule.update(sensor=r["sensor"], temp=t, curve=r["curve"], hardware=on_dev)
                    if on_dev and t is not None:
                        rule["duty"] = round(duty_for(r["curve"], t), 1)  # what the device is running
                rules.append(rule)
            return {"version": __version__, "profile": self.profile, "profiles": list(self.cfg["profiles"]),
                    "temps": self.temps, "rpms": self.rpms, "info": self.info, "rules": rules,
                    "devices": {n: {"online": bool(self.online.get(n)), "error": self.errors.get(n),
                                    "description": getattr(d, "description", n)}
                                for n, d in self.devices.items()}}

    def handle(self, req):
        if not isinstance(req, dict):
            raise ValueError("request must be a JSON object")
        cmd = req.get("cmd")
        if cmd == "status":
            return self.status()
        if cmd == "history":
            with self.lock:
                return {"interval": self.cfg["interval"], "series": {k: list(v) for k, v in self.history.items()}}
        if cmd == "profile":
            self.set_profile(req.get("name"))
            return self.status()
        if cmd == "set_curve":
            self.set_curve(req.get("profile"), req.get("fan"), req.get("curve"))
            return self.status()
        raise ValueError("unknown command %r" % cmd)

    def shutdown(self):
        with self.lock:
            self.closed = True
            for fan in list(self.touched):
                d, _, ch = fan.partition(":")
                try:  # try every channel, even on a device that just errored
                    self.devices[d].set_auto(ch)
                    self.touched.discard(fan)
                except Exception as e:
                    log.error("could not release %s: %s", fan, e)
            for name, dev in self.devices.items():
                self.online[name] = False
                try:
                    dev.close()
                except Exception:
                    pass
            log.info("released fans%s", "" if not self.touched else " except " + ", ".join(sorted(self.touched)))


def _lock(mode):
    """Running daemons share LOCK_FILE; releasing fans without a config needs it exclusively.
    Returns the open file that holds the lock, or None. The kernel frees it after a crash."""
    try:
        f = open(LOCK_FILE, "a", opener=lambda p, flags: os.open(p, flags, 0o600))
    except OSError as e:
        log.warning("no lock: %s", e)
        return None
    try:
        fcntl.flock(f, mode)
    except OSError as e:
        log.warning("no lock: %s: %s", LOCK_FILE, e)
        f.close()
        return None
    return f


def _running(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        return probe.connect_ex(path) == 0


def serve(daemon, path, group):
    if _running(path):  # two daemons would fight over the fans
        raise RuntimeError("another aiocoold is already running on %s" % path)
    if os.path.exists(path):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    try:
        gid = grp.getgrnam(group).gr_gid
        os.chown(path, 0, gid)
        os.chmod(path, 0o660)   # root + group may switch profiles / edit curves
    except (KeyError, PermissionError):
        os.chmod(path, 0o600)   # no such group: root only
        log.warning("group %r missing: socket is root-only", group)
    srv.listen(MAX_CLIENTS)
    slots = threading.BoundedSemaphore(MAX_CLIENTS)

    def client(conn):
        try:
            with conn:
                conn.settimeout(5)
                try:
                    buf = b""
                    while not buf.endswith(b"\n") and len(buf) < 65536:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    resp = {"ok": True, "data": daemon.handle(json.loads(buf or b"{}"))}
                except (ValueError, TypeError) as e:
                    resp = {"ok": False, "error": str(e)}
                except Exception as e:
                    log.exception("request failed")
                    resp = {"ok": False, "error": "internal error: %s" % e}
                try:
                    conn.sendall(json.dumps(resp).encode() + b"\n")
                except OSError:
                    pass
        finally:
            slots.release()

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            if not slots.acquire(blocking=False):
                conn.close()  # too many clients at once
                continue
            try:
                threading.Thread(target=client, args=(conn,), daemon=True).start()
            except RuntimeError:
                slots.release()
                conn.close()

    threading.Thread(target=loop, daemon=True).start()
    return srv


def main(argv=None):
    ap = argparse.ArgumentParser(prog="aiocoold", description="aiocool cooling daemon (run as root)")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load(a.config)
        d = Daemon(cfg)
    except Exception as e:  # ConfigError, or a wrong type or driver that load() lets through
        log.error("config: %s", e)
        state_file, sock = state_and_socket(a.config)
        lock = _lock(fcntl.LOCK_EX | fcntl.LOCK_NB)
        if lock:
            with lock:
                if not _running(sock):
                    hwmon.release_saved(os.path.dirname(state_file))
        else:
            log.error("fans not released: another aiocoold is running, or that can't be ruled out")
        return 2
    lock = _lock(fcntl.LOCK_SH)  # before any fan is touched, until they are handed back
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(s) != signal.SIG_IGN:  # nohup
            signal.signal(s, lambda *_: stop.set())
    try:
        srv = serve(d, cfg["socket"], cfg["socket_group"])
    except RuntimeError as e:
        log.error("%s", e)
        if lock:
            lock.close()
        return 1
    log.info("aiocoold %s: profile %s, socket %s", __version__, d.profile, cfg["socket"])
    try:
        d.set_profile(d.profile)
        while not stop.wait(cfg["interval"]):
            d.tick()
    finally:
        srv.close()
        d.shutdown()
        try:
            os.unlink(cfg["socket"])
        except OSError:
            pass
        if lock:
            lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
