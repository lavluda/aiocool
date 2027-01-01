"""Config file loading and validation (TOML). See examples/ for full files."""
import os
import re

try:
    import tomllib  # Python 3.11+
except ImportError:  # 3.9 / 3.10
    import tomli as tomllib

from . import DEFAULT_SOCKET
from .curve import validate as validate_curve

DEFAULT_STATE = "/var/db/aiocool/state.json" if not os.path.isdir("/var/lib") else "/var/lib/aiocool/state.json"


class ConfigError(Exception):
    pass


def _ref(ref, devices, what):
    dev, sep, local = str(ref).partition(":")
    if not sep or not local:
        raise ConfigError("%s %r must look like '<device>:<id>'" % (what, ref))
    if dev not in devices:
        raise ConfigError("%s %r: no device named %r" % (what, ref, dev))
    return dev, local


def _rule(r, devices, where):
    if not isinstance(r, dict) or "fan" not in r:
        raise ConfigError("%s: each fan rule needs 'fan = \"<device>:<channel>\"'" % where)
    modes = [k for k in ("curve", "duty", "auto") if k in r]
    if len(modes) != 1:
        raise ConfigError("%s: fan %s needs exactly one of curve / duty / auto" % (where, r["fan"]))
    out = {"fan": r["fan"], "device": None, "channel": None}
    out["device"], out["channel"] = _ref(r["fan"], devices, "fan")
    if "curve" in r:
        if "sensor" not in r:
            raise ConfigError("%s: curve rule for %s needs a 'sensor'" % (where, r["fan"]))
        _ref(r["sensor"], devices, "sensor")
        try:
            out["curve"] = validate_curve(r["curve"])
        except ValueError as e:
            raise ConfigError("%s: fan %s: %s" % (where, r["fan"], e))
        out["sensor"] = r["sensor"]
        out["hardware"] = bool(r.get("hardware", False))
        if out["hardware"] and _ref(r["sensor"], devices, "sensor")[0] != out["device"]:
            # an on-device curve follows the device's own (liquid) sensor, nothing else
            raise ConfigError("%s: fan %s: hardware = true needs a sensor on the same device" % (where, r["fan"]))
        out["mode"] = "curve"
    elif "duty" in r:
        d = r["duty"]
        if isinstance(d, bool) or not isinstance(d, (int, float)) or not 0 <= d <= 100:
            raise ConfigError("%s: fan %s: duty must be 0-100" % (where, r["fan"]))
        out["duty"], out["mode"] = float(d), "duty"
    else:
        out["mode"] = "auto"
    return out


def parse(data):
    devices = data.get("devices") or {}
    if not devices:
        raise ConfigError("no [devices.<name>] sections")
    for name, spec in devices.items():
        if ":" in name:
            raise ConfigError("device name %r must not contain ':'" % name)
        if not isinstance(spec, dict) or "driver" not in spec:
            raise ConfigError("device %r needs a 'driver'" % name)
    profiles = {}
    for pname, p in (data.get("profiles") or {}).items():
        init = p.get("init") or {}
        for dev in init:
            if dev not in devices:
                raise ConfigError("profile %s: init for unknown device %r" % (pname, dev))
        fans = [_rule(r, devices, "profile " + pname) for r in p.get("fans") or []]
        if len({f["fan"] for f in fans}) != len(fans):
            raise ConfigError("profile %s: a fan is listed twice" % pname)
        profiles[pname] = {"init": init, "fans": fans}
    if not profiles:
        raise ConfigError("no [profiles.<name>] sections")
    default = data.get("default_profile", next(iter(profiles)))
    if default not in profiles:
        raise ConfigError("default_profile %r is not defined" % default)
    try:
        interval = float(data.get("interval", 2.0))
        hysteresis = float(data.get("hysteresis", 2.0))
    except (TypeError, ValueError):
        raise ConfigError("interval and hysteresis must be numbers")
    if not 0.5 <= interval <= 30:
        raise ConfigError("interval must be 0.5-30 seconds")
    if not 0 <= hysteresis <= 10:
        raise ConfigError("hysteresis must be 0-10 (%)")
    return {
        "interval": interval,
        "hysteresis": hysteresis,
        "socket": data.get("socket", DEFAULT_SOCKET),
        "socket_group": data.get("socket_group", "aiocool"),
        "state_file": data.get("state_file", DEFAULT_STATE),
        "default_profile": default,
        "devices": devices,
        "profiles": profiles,
    }


def load(path):
    try:
        with open(path, "rb") as f:
            return parse(tomllib.load(f))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError("%s: %s" % (path, e))
    except OSError as e:
        raise ConfigError(str(e))


def state_and_socket(path):
    """state_file and socket of a config that may not parse; the defaults if they can't be found."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        text = ""
    out = []
    for key, default in (("state_file", DEFAULT_STATE), ("socket", DEFAULT_SOCKET)):
        m = re.search(r"""^[ \t]*%s[ \t]*=[ \t]*(["'])(.+?)\1""" % key, text, re.M)
        out.append(m.group(2) if m else default)
    return out
