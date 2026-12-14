"""AIO coolers through liquidctl (Corsair Hydro/iCUE, NZXT Kraken, EVGA CLC, Asetek, MSI
Coreliquid, Aquacomputer, ...). liquidctl runs on Linux, the BSDs, macOS and Windows; the
device list and which channels/options exist come from liquidctl, not from this file."""
from . import ChannelError, DeviceError, slug

# Loaded into the cooler when aiocool lets go of a fan channel (shutdown, or 'auto' rule),
# so the radiator keeps a sane curve even with no software running. Liquid °C -> duty %.
SAFE_CURVE = [(25, 35), (35, 50), (40, 70), (45, 100)]


def _unsupported():
    from liquidctl.error import NotSupportedByDevice, NotSupportedByDriver
    return (NotSupportedByDevice, NotSupportedByDriver, NotImplementedError)


class LiquidctlDevice:
    def __init__(self, name, match=None, index=0):
        self.name, self.match, self.index = name, match, int(index)
        self.dev = None

    def open(self):
        try:
            from liquidctl import find_liquidctl_devices
        except ImportError:
            raise DeviceError("liquidctl is not installed (pip install liquidctl, or your distro's package)")
        devs = list(find_liquidctl_devices(match=self.match))
        if len(devs) <= self.index:
            raise DeviceError("no liquidctl device matching %r" % (self.match or "*"))
        self.dev = devs[self.index]
        self.dev.connect()
        self.description = self.dev.description

    def close(self):
        if self.dev:
            try:
                self.dev.disconnect()
            finally:
                self.dev = None

    def init(self, **kwargs):
        self.dev.initialize(**kwargs)

    def read(self):
        temps, rpms, info = {}, {}, {}
        for key, value, unit in self.dev.get_status():
            k = slug(key)
            if unit == "°C":
                temps[k] = float(value)
            elif unit == "rpm":
                rpms[k] = int(value)
            else:
                info[k] = ("%s %s" % (value, unit)).strip()
        return temps, rpms, info

    def set_duty(self, channel, pct):
        try:
            self.dev.set_fixed_speed(channel, int(round(pct)))
        except (ValueError, KeyError) + _unsupported() as e:  # unknown channel / no fixed speed
            raise ChannelError("%s: %s" % (channel, str(e) or type(e).__name__))

    def hw_curve(self, channel, points):
        """True = curve now runs in the cooler; False = this cooler/channel can't do that."""
        try:
            self.dev.set_speed_profile(channel, [(int(t), int(round(d))) for t, d in points])
            return True
        except _unsupported():
            return False
        except (ValueError, KeyError) as e:  # unknown channel, too many points, ...
            raise ChannelError("%s: %s" % (channel, e))

    def set_auto(self, channel):
        if not self.hw_curve(channel, SAFE_CURVE):
            self.set_duty(channel, 100)  # no on-device curve: full speed is the only safe hands-off state
