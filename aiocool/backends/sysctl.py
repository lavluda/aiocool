"""BSD temperature sensors via sysctl(8). Read-only: the BSDs expose no generic motherboard
fan-control interface, so fan control there goes through liquidctl (USB AIOs) only.

FreeBSD:  dev.cpu.0.temperature (coretemp/amdtemp)  -> "45.0C"
OpenBSD:  hw.sensors.cpu0.temp0 / hw.sensors.ksmn0.temp0 -> "45.00 degC"
NetBSD:   envstat is the usual tool; point 'oids' at whatever sysctl your driver exports."""
import re
import subprocess

from . import ChannelError, DeviceError

DEFAULT_OIDS = ["dev.cpu.0.temperature", "hw.sensors.cpu0.temp0", "hw.sensors.ksmn0.temp0",
                "hw.acpi.thermal.tz0.temperature"]
_NUM = re.compile(r"-?\d+(\.\d+)?")


def _sysctl(oid):
    try:
        out = subprocess.run(["sysctl", "-n", oid], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = _NUM.search(out.stdout) if out.returncode == 0 else None
    return float(m.group()) if m else None


class SysctlDevice:
    def __init__(self, name, oids=None):
        """oids: {sensor_id: oid}. Omitted -> probe DEFAULT_OIDS and keep those that answer."""
        self.name, self.oids = name, dict(oids or {})

    def open(self):
        if not self.oids:
            self.oids = {o.replace(".", "_"): o for o in DEFAULT_OIDS if _sysctl(o) is not None}
        if not self.oids:
            raise DeviceError("no temperature sysctl found; load coretemp/amdtemp or set 'oids'")
        self.description = "sysctl " + ", ".join(self.oids.values())

    def close(self):
        pass

    def init(self, **kwargs):
        pass

    def read(self):
        temps = {}
        for sid, oid in self.oids.items():
            v = _sysctl(oid)
            if v is not None:
                temps[sid] = v
        return temps, {}, {}

    def set_duty(self, channel, pct):
        raise ChannelError("sysctl devices are sensors only")

    def set_auto(self, channel):
        pass

    def hw_curve(self, channel, points):
        return False
