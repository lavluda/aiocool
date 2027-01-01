<div align="center">

<img src="packaging/desktop/io.github.aiocool.Aiocool.svg" width="96" alt="aiocool icon">

# aiocool

**Control AIO liquid coolers and fans on Linux and the BSDs.**

[![CI](https://github.com/lavluda/aiocool/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/lavluda/aiocool/actions/workflows/test.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](https://github.com/lavluda/aiocool/blob/main/pyproject.toml)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20BSD-informational)](#install)
[![License](https://img.shields.io/github/license/lavluda/aiocool)](https://github.com/lavluda/aiocool/blob/main/LICENSE)
[![Open issues](https://img.shields.io/github/issues/lavluda/aiocool)](https://github.com/lavluda/aiocool/issues)

[Features](#features) · [Safety](#safety) · [Install](#install) · [Use](#use) · [Config](#config) · [License](#license)

![aiocool overview: live temperatures, pump and fan speeds](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/overview.png)

</div>

A root daemon that runs fan curves, a CLI, and a GTK 4 / libadwaita desktop app with live graphs,
profile switching and a drag-and-drop curve editor.

| Sensors | Gaming profile |
|---|---|
| ![Sensors page with per-device readings](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/sensors.png) | ![Overview after switching to the Gaming profile](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/gaming.png) |

![Cooling page: drag-and-drop fan curve editor](https://raw.githubusercontent.com/lavluda/aiocool/main/docs/screenshots/curves.png)

## Features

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

- A curve whose sensor stops answering drives its fan to 100 %. So does a cooler whose status can
  no longer be read, as long as it still takes commands.
- A device that disappears (USB reset, cooler power cycle) is retried every tick and fully
  re-applied when it comes back.
- On exit every channel aiocool touched is handed back: motherboard headers to their original
  firmware mode, AIO fans to a safe curve stored inside the cooler. Motherboard headers left in
  manual mode by a crash are handed back on the next start, even if the config is broken
  (unless another aiocoold is running).
- `hardware = true` curves run inside the cooler, so they keep working if the daemon dies.
- Curves are rejected unless they are finite, never slow a fan as temperature rises, and reach
  100 % by 95 °C - whether they come from the config, the CLI or the GUI.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/lavluda/aiocool/main/install.sh | sh
```

The script installs the system packages (apt, dnf, pacman or FreeBSD pkg), puts aiocool in
`/opt/aiocool`, sets up the service and the `aiocool` group, and writes a starter config if
there is none. It starts the daemon only once the config has profiles. Run it again to upgrade.

### Manual install

Needs Python 3.9+, `liquidctl` for AIOs, and for the desktop app GTK 4 + libadwaita (1.7+) with
PyGObject:

| System | Packages |
|---|---|
| Debian 13 / Ubuntu 25.04+ | `python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1` |
| Fedora | `python3-gobject gtk4 libadwaita` |
| Arch | `python-gobject gtk4 libadwaita` |
| FreeBSD | `py311-gobject3 gtk4 libadwaita` |

```sh
sudo python3 -m venv --system-site-packages /opt/aiocool/venv
sudo /opt/aiocool/venv/bin/pip install .       # '.[aio]' instead of . pulls liquidctl from PyPI
sudo ln -s /opt/aiocool/venv/bin/aiocool* /usr/local/bin/
sudo mkdir -p /etc/aiocool
sudo aiocool detect | sudo tee /etc/aiocool/config.toml  # starter config, then edit (see examples/)
sudo groupadd --system aiocool && sudo usermod -aG aiocool $USER   # non-root profile switching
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

## Contributing

Bug reports and pull requests are welcome. For a large change, please
[open an issue](https://github.com/lavluda/aiocool/issues) first. Run `python3 -m unittest discover -s tests` before you send a pull request.

## Sponsor

aiocool is sponsored by [workforfun.net](https://workforfun.net).

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
