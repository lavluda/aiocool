"""aiocool command line: status, profile switching, curve editing, hardware detection."""
import argparse
import json
import sys

from . import DEFAULT_SOCKET, __version__
from .client import ClientError, request
from .curve import fmt, parse


def show(st):
    print("profile: %s   (available: %s)" % (st["profile"], ", ".join(st["profiles"])))
    for n, d in st["devices"].items():
        print("  device %-8s %s  %s" % (n, "online " if d["online"] else "OFFLINE", d["error"] or d["description"]))
    label = lambda k: st["info"].get(k + "_label", "")
    for k, v in sorted(st["temps"].items()):
        print("  %-30s %6.1f °C  %s" % (k, v, label(k)))
    for k, v in sorted(st["rpms"].items()):
        print("  %-30s %6d rpm %s" % (k, v, label(k)))
    for k, v in sorted(st["info"].items()):
        if not k.endswith("_label"):
            print("  %-30s %s" % (k, v))
    print("rules:")
    for r in st["rules"]:
        d = "-" if r["duty"] is None else "%.0f%%" % r["duty"]
        extra = ""
        if r["mode"] == "curve":
            t = "?" if r["temp"] is None else "%.1f°C" % r["temp"]
            extra = "%s=%s  [%s]%s" % (r["sensor"], t, fmt(r["curve"]), "  (on-device)" if r["hardware"] else "")
        print("  %-18s %-6s %5s  %s%s" % (r["fan"], r["mode"], d, extra, "  ERROR: " + r["error"] if r.get("error") else ""))


def detect():
    """Print the hardware aiocool can see, as a starting config."""
    print("# aiocool detect - paste into /etc/aiocool/config.toml and edit\n")
    try:
        from liquidctl import find_liquidctl_devices
        descs = []
        for i, d in enumerate(find_liquidctl_devices()):
            index = sum(d.description.lower() in x.lower() for x in descs)  # earlier devices 'match' also finds
            descs.append(d.description)
            print('[devices.aio%s]\ndriver = "liquidctl"\nmatch = "%s"\n%s'
                  % (i or "", d.description, "index = %d\n" % index if index else ""))
    except ImportError:
        print("# liquidctl not installed: no AIO detection\n")
    from .backends import hwmon, slug
    import os
    if os.path.isdir(hwmon.ROOT):
        chips, keys = [], set()
        for name, path in hwmon.chips():
            index = chips.count(name)  # e.g. two NVMe drives
            chips.append(name)
            key = slug(name) + (str(index) if index else "")
            while key in keys:
                key += "_"
            keys.add(key)
            pwms = sorted(f for f in os.listdir(path) if f.startswith("pwm") and f[3:].isdigit())
            temps = sorted(f[:-6] for f in os.listdir(path) if f.startswith("temp") and f.endswith("_input"))
            print('# %s: temps %s%s\n[devices.%s]\ndriver = "hwmon"\nchip = "%s"\n%s'
                  % (path, " ".join(temps) or "-", ("  fan channels " + " ".join(pwms)) if pwms else "",
                     key, name, "index = %d\n" % index if index else ""))
    else:
        print('[devices.cpu]\ndriver = "sysctl"   # BSD: probes dev.cpu.0.temperature / hw.sensors\n')


def main(argv=None):
    ap = argparse.ArgumentParser(prog="aiocool", description="Control AIO coolers and fans via aiocoold.")
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("status", help="sensors, fans and active rules")
    s.add_argument("--json", action="store_true")
    p = sub.add_parser("profile", help="switch profile (e.g. gaming / normal)")
    p.add_argument("name")
    c = sub.add_parser("curve", help="change a curve: aiocool curve normal aio:fan '30:30 45:60 55:100'")
    c.add_argument("profile")
    c.add_argument("fan")
    c.add_argument("points")
    sub.add_parser("detect", help="list hardware and print a starter config (no daemon needed)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "detect":
            detect()
        elif a.cmd == "profile":
            print("profile -> %s" % request("profile", a.socket, name=a.name)["profile"])
        elif a.cmd == "curve":
            request("set_curve", a.socket, profile=a.profile, fan=a.fan, curve=parse(a.points))
            print("curve saved")
        else:
            st = request("status", a.socket)
            print(json.dumps(st, indent=2)) if getattr(a, "json", False) else show(st)
    except (ClientError, ValueError) as e:
        print("aiocool: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
