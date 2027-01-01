"""Linux hwmon (sysfs): CPU/GPU/NVMe temperatures and motherboard fan headers.
Select the chip by its hwmon 'name' (k10temp, coretemp, nct6687, it8689, amdgpu, nvme, ...);
hwmonN numbers change between boots, names do not."""
import glob
import json
import logging
import os

from . import ChannelError, DeviceError

log = logging.getLogger("aiocoold")
ROOT = "/sys/class/hwmon"
FRIENDLY = {  # chip name -> (what it is, vendor part) for display only
    "k10temp": ("CPU", "AMD k10temp"), "coretemp": ("CPU", "Intel coretemp"), "zenpower": ("CPU", "AMD zenpower"),
    "amdgpu": ("GPU", "AMD Radeon"), "nouveau": ("GPU", "NVIDIA nouveau"), "nvme": ("SSD", "NVMe"),
    "drivetemp": ("Drive", "SATA"), "spd5118": ("Memory", "DDR5 SPD"), "jc42": ("Memory", "DDR4 SPD"),
}


def _read(path):
    with open(path) as f:
        return f.read().strip()


def _write(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def chips():
    """[(name, path)] of every hwmon chip on this machine."""
    out = []
    for p in sorted(glob.glob(os.path.join(ROOT, "hwmon*"))):
        try:
            out.append((_read(p + "/name"), p))
        except OSError:
            pass
    return out


class HwmonDevice:
    def __init__(self, name, chip, index=0, state_dir=None):
        self.name, self.chip, self.index = name, chip, int(index)
        self.path = None
        # pwmN -> pwmN_enable value before aiocool first took the channel over. Kept on disk so a
        # crash + restart doesn't mistake our own manual mode (1) for the firmware's mode.
        self.state = os.path.join(state_dir, "hwmon-%s-%d.json" % (chip, self.index)) if state_dir else None
        self.saved = {}

    def open(self):
        found = [p for n, p in chips() if n == self.chip]
        if len(found) <= self.index:
            raise DeviceError("no hwmon chip named %r (is its driver loaded?)" % self.chip)
        self.path = found[self.index]
        kind, part = FRIENDLY.get(self.chip, (None, None))
        if not kind and self.chip.startswith(("nct", "it8", "w83", "f71", "asus", "dell", "thinkpad")):
            kind, part = "Motherboard", self.chip.upper().replace("NCT", "Nuvoton NCT").replace("IT8", "ITE IT8")
        self.description = "%s · %s" % (kind, part) if kind else "Sensor chip · %s" % self.chip
        if self.state:
            try:
                with open(self.state) as f:
                    self.saved = {k: str(v) for k, v in json.load(f).items()}
            except (OSError, ValueError, AttributeError):  # missing or damaged
                pass

    def _persist(self):
        if not self.state:
            return
        os.makedirs(os.path.dirname(self.state), exist_ok=True)
        with open(self.state + ".tmp", "w") as f:
            json.dump(self.saved, f)
        os.replace(self.state + ".tmp", self.state)

    def close(self):
        pass

    def init(self, **kwargs):
        pass

    def read(self):
        if not os.path.isdir(self.path):  # driver reloaded / chip renumbered
            raise DeviceError("%s disappeared" % self.path)
        temps, rpms, info = {}, {}, {}
        for f in glob.glob(self.path + "/temp*_input"):
            n = os.path.basename(f)[:-6]
            try:
                if os.path.exists(self.path + "/%s_fault" % n) and _read(self.path + "/%s_fault" % n) != "0":
                    continue  # unconnected or broken sensor: the value is meaningless
                temps[n] = int(_read(f)) / 1000.0
            except (OSError, ValueError):
                continue
            if os.path.exists(self.path + "/%s_label" % n):
                info[n + "_label"] = _read(self.path + "/%s_label" % n)
        for f in glob.glob(self.path + "/fan*_input"):
            n = os.path.basename(f)[:-6]
            try:
                rpms[n] = int(_read(f))
            except (OSError, ValueError):
                continue
            if os.path.exists(self.path + "/%s_label" % n):
                info[n + "_label"] = _read(self.path + "/%s_label" % n)
        return temps, rpms, info

    def _pwm(self, channel):
        if not (channel.startswith("pwm") and channel[3:].isdigit()):
            raise ChannelError("hwmon channel must look like pwm1, got %r" % channel)
        p = "%s/%s" % (self.path, channel)
        if not (os.path.exists(p) and os.path.exists(p + "_enable")):
            raise ChannelError("%s has no controllable %s" % (self.chip, channel))
        return p

    def set_duty(self, channel, pct):
        p = self._pwm(channel)
        try:
            if channel not in self.saved:
                self.saved[channel] = _read(p + "_enable")
                self._persist()
            _write(p + "_enable", 1)  # 1 = manual on every hwmon driver
            try:
                _write(p, int(round(pct * 2.55)))
            except OSError:
                _write(p + "_enable", self.saved[channel])  # not stuck in manual mode at the old speed
                raise
        except OSError as e:  # only this header; read() notices when the whole chip is gone
            raise ChannelError("%s: %s" % (channel, e)) from e

    def set_auto(self, channel):
        # Only undo what we changed; the saved enable value is the firmware's own mode.
        if channel in self.saved:
            orig, p = self.saved[channel], self._pwm(channel)
            try:
                if orig == "1":  # it was manual before us too: leave it manual but at full speed
                    _write(p, 255)
                else:
                    _write(p + "_enable", orig)
                del self.saved[channel]
                self._persist()
            except OSError as e:
                raise ChannelError("%s: %s" % (channel, e)) from e

    def hw_curve(self, channel, points):
        return False


def release_saved(state_dir):
    """Hand back every channel a crashed run left in manual mode, without needing a config."""
    for path in glob.glob(os.path.join(glob.escape(state_dir), "hwmon-*-*.json")):
        chip, _, index = os.path.basename(path)[len("hwmon-"):-len(".json")].rpartition("-")
        try:
            dev = HwmonDevice(chip, chip, index, state_dir)
            dev.open()
        except (DeviceError, ValueError) as e:
            log.error("could not release the fans of %s: %s", chip, e)
            continue
        for ch in list(dev.saved):
            try:
                dev.set_auto(ch)
                log.info("released %s:%s", chip, ch)
            except ChannelError as e:
                log.error("could not release %s: %s", chip, e)
