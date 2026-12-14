# aiocool

Control AIO liquid coolers and fans on Linux and the BSDs: a root daemon that runs fan curves,
a CLI, and a GTK 4 / libadwaita desktop app with live graphs, profile switching and a
drag-and-drop curve editor.

![aiocool overview: live temperatures, pump and fan speeds](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/overview.png)

| Sensors | Gaming profile |
|---|---|
| ![Sensors page with per-device readings](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/sensors.png) | ![Overview after switching to the Gaming profile](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/gaming.png) |

![Cooling page: drag-and-drop fan curve editor](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/curves.png)

- **AIO coolers** through [liquidctl](https://github.com/liquidctl/liquidctl): Corsair Hydro /
  iCUE, NZXT Kraken, EVGA CLC, Asetek, MSI Coreliquid, Aquacomputer and the rest of its list.
  Pump modes and the cooler's own (on-device) fan curves are used when the cooler supports them.
- **Motherboard fans and sensors** on Linux through hwmon (`nct6687`, `nct6775`, `it87`, ...),
  plus any hwmon temperature (CPU `k10temp`/`coretemp`, `amdgpu`, `nvme`).
- **BSD sensors** through `sysctl` (FreeBSD `dev.cpu.N.temperature`, OpenBSD `hw.sensors`).
  The BSDs have no generic motherboard fan-control interface, so on BSD fan control is AIO-only.

Tested hardware: Corsair Hydro H100i Pro on an MSI PRO B850-P (Debian 13). Everything else is
supported through liquidctl/hwmon but not yet tested on real hardware.

## Safety

- A curve whose sensor stops answering drives its fan to 100 %.
- A device that disappears (USB reset, cooler power cycle) is retried every tick and fully
  re-applied when it comes back.
- On exit every channel aiocool touched is handed back: motherboard headers to their original
  firmware mode, AIO fans to a safe curve stored inside the cooler.
- `hardware = true` curves run inside the cooler, so they keep working if the daemon dies.
- Curves are rejected unless they are finite, never slow a fan as temperature rises, and reach
  100 % by 95 °C - whether they come from the config, the CLI or the GUI.

## Install

Needs Python 3.9+, `liquidctl` for AIOs, and for the desktop app GTK 4 + libadwaita (1.7+) with
PyGObject:

| System | Packages |
|---|---|
| Debian 13 / Ubuntu 25.04+ | `python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1` |
| Fedora | `python3-gobject gtk4 libadwaita` |
| Arch | `python-gobject gtk4 libadwaita` |
| FreeBSD | `py311-gobject3 gtk4 libadwaita` |

```sh
python3 -m venv --system-site-packages /opt/aiocool/venv
/opt/aiocool/venv/bin/pip install .            # add '.[aio]' to pull liquidctl from PyPI
ln -s /opt/aiocool/venv/bin/aiocool* /usr/local/bin/
sudo aiocool detect > /etc/aiocool/config.toml # starter config, then edit (see examples/)
groupadd --system aiocool && usermod -aG aiocool $USER   # non-root profile switching
```

Service files: `packaging/systemd`, `packaging/openrc`, `packaging/freebsd`.
Desktop entry and icon: `packaging/desktop/` (install to `share/applications` and
`share/icons/hicolor/scalable/apps`).
Gamemode integration: `packaging/gamemode/README.md`.

## Use

```sh
aiocool status                                  # sensors, fans, active rules
aiocool profile gaming                          # switch profile
aiocool curve normal aio:fan '30:30 45:60 55:100'  # edit a curve (saved across restarts)
aiocool-gui [--page cooling]                    # the desktop app (Alt+1/2/3 switch pages)
```

## Config

TOML, see `examples/h100i-pro.toml` (annotated) and `examples/generic.toml`. Devices get a short
name; every sensor and fan is then addressed as `<device>:<id>`, e.g. `aio:liquid_temperature`,
`board:pwm6`. Each profile lists fan rules with exactly one of `curve` (+ `sensor`), `duty` or
`auto`, and optional per-device `init` options such as `pump_mode`.

## Tests

```sh
python3 -m unittest discover -s tests
```

## Sponsor

aiocool is sponsored by [workforfun.net](https://workforfun.net).

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
