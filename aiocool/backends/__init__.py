"""Hardware backends. Every backend exposes the same small interface:

    open()                  connect; raise DeviceError if the hardware is missing
    close()
    init(**kwargs)          one-time/profile setup (e.g. pump_mode) - may be a no-op
    read()                  -> (temps {id: °C}, rpms {id: rpm}, info {id: str})
    set_duty(channel, pct)  fixed duty 0-100
    set_auto(channel)       hand the channel back to firmware / a safe built-in curve
    hw_curve(channel, pts)  load a curve into the device itself -> True, or False if unsupported

Ids returned by read() and channel names are local to the device; the daemon prefixes them
with the device name from the config ("aio:liquid_temperature", "board:pwm6").
"""
import re


class DeviceError(Exception):
    """The whole device is gone or broken: the daemon closes it and retries."""


class ChannelError(Exception):
    """One channel can't do what was asked (unknown channel, unsupported mode): the rule
    fails, the device and its other fans keep working."""


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def make(name, spec, state_dir=None):
    driver = spec.get("driver")
    opts = {k: v for k, v in spec.items() if k != "driver"}
    if driver == "liquidctl":
        from .liquidctl_dev import LiquidctlDevice
        return LiquidctlDevice(name, **opts)
    if driver == "hwmon":
        from .hwmon import HwmonDevice
        return HwmonDevice(name, state_dir=state_dir, **opts)
    if driver == "sysctl":
        from .sysctl import SysctlDevice
        return SysctlDevice(name, **opts)
    raise DeviceError("device %r: unknown driver %r (liquidctl, hwmon, sysctl)" % (name, driver))
