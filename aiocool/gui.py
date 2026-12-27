"""aiocool-gui: GTK 4 + libadwaita front end for aiocoold.

Pages: Overview (key metrics, temperature history, fan gauges), Cooling (interactive curve
editor per fan), Sensors (every sensor by device). All daemon calls run off the UI thread.
Packages: Debian/Ubuntu python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1;
Fedora python3-gobject gtk4 libadwaita; Arch python-gobject gtk4 libadwaita;
FreeBSD py311-gobject3 gtk4 libadwaita."""
import collections
import math
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_foreign("cairo")
import cairo  # noqa: E402
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango, PangoCairo  # noqa: E402

from . import DEFAULT_SOCKET, __version__  # noqa: E402
from .client import ClientError, request  # noqa: E402
from .curve import FULL_SPEED_BY, duty_for, validate  # noqa: E402

APP_ID = "io.github.aiocool.Aiocool"
POLL_S = 2
HISTORY = 150                     # samples kept per series (5 min at 2 s)
MAX_POINTS = 7                    # most coolers store 7 curve points or fewer
T_MIN, T_MAX = 20, 100            # curve editor temperature axis
PALETTE = ["#3584e4", "#2ec27e", "#f5c211", "#ff7800", "#e01b24", "#9141ac", "#26a1a2"]
PRESETS = {
    "Silent": [(30, 20), (40, 30), (50, 50), (58, 80), (65, 100)],
    "Balanced": [(30, 30), (40, 40), (45, 55), (50, 70), (55, 85), (58, 100)],
    "Performance": [(30, 50), (38, 65), (45, 85), (50, 100)],
}

HINT = ("Drag a point to change it · double-click to add · right-click to remove. "
        "The red zone marks where every curve must already be at 100%.")
CSS = b"""
.metric-tile { padding: 18px 20px 14px 20px; }
.metric-caption { font-weight: 600; font-size: 0.82em; letter-spacing: 0.04em; opacity: 0.65; }
.metric-value { font-size: 2.35em; font-weight: 800; font-feature-settings: "tnum"; }
.metric-unit { font-size: 1.05em; font-weight: 600; opacity: 0.6; }
.metric-sub { font-size: 0.85em; opacity: 0.65; font-feature-settings: "tnum"; }
.section-title { font-weight: 700; font-size: 1.05em; }
.chart-card, .fan-card, .curve-card { padding: 18px 20px; }
.legend-dot { min-width: 10px; min-height: 10px; border-radius: 99px; }
.badge { padding: 2px 10px; border-radius: 99px; font-size: 0.78em; font-weight: 700; }
.badge.accent { background: alpha(@accent_bg_color, 0.18); color: @accent_color; }
.badge.ok { background: alpha(@success_color, 0.18); color: @success_color; }
.badge.warn { background: alpha(@warning_color, 0.2); color: @warning_color; }
.badge.bad { background: alpha(@error_color, 0.18); color: @error_color; }
.duty-big { font-size: 1.6em; font-weight: 800; font-feature-settings: "tnum"; }
.hint { font-size: 0.85em; opacity: 0.6; }
.value-cell { font-feature-settings: "tnum"; font-weight: 600; }
""" + "".join(".dot-%d { background: %s; }\n" % (i, c) for i, c in enumerate(PALETTE)).encode()


# ---------------------------------------------------------------- helpers ------------------------
def rgba(hexstr, alpha=1.0):
    c = Gdk.RGBA()
    c.parse(hexstr)
    c.alpha = alpha
    return c


def temp_hex(t):
    if t is None:
        return "#77767b"
    return "#2ec27e" if t < 50 else "#f5c211" if t < 70 else "#ff7800" if t < 85 else "#e01b24"


def set_src(cr, c, alpha=None):
    cr.set_source_rgba(c.red, c.green, c.blue, c.alpha if alpha is None else alpha)


def accent():
    try:
        return Adw.StyleManager.get_default().get_accent_color_rgba()
    except Exception:
        return rgba("#3584e4")


def text(widget, cr, s, x, y, align="left", valign="top", alpha=0.55, size=None, bold=False):
    layout = widget.create_pango_layout(s)
    if size or bold:
        fd = widget.get_pango_context().get_font_description().copy()
        if size:
            fd.set_size(int(size * Pango.SCALE))
        if bold:
            fd.set_weight(Pango.Weight.BOLD)
        layout.set_font_description(fd)
    w, h = layout.get_pixel_size()
    x -= {"left": 0, "center": w / 2, "right": w}[align]
    y -= {"top": 0, "middle": h / 2, "bottom": h}[valign]
    set_src(cr, widget.get_color(), alpha)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    return w, h


def nice_name(st, key):
    """Human name for a sensor/fan id like 'board:temp3' or 'aio:liquid_temperature'."""
    dev, _, local = key.partition(":")
    label = st["info"].get(key + "_label")
    if label:
        return label
    return local.replace("_", " ").replace("temperature", "temp").strip().capitalize()


def fan_name(st, ref):
    dev, _, ch = ref.partition(":")
    if ch.startswith("pwm") and ch[3:].isdigit():
        lab = st["info"].get("%s:fan%s_label" % (dev, ch[3:]))
        if lab:
            return lab
    if ch == "fan":
        return "Radiator fans"
    return ch.replace("_", " ").capitalize()


def device_name(st, dev):
    d = st["devices"].get(dev, {})
    return d.get("description") or dev


def run_async(fn, done=None):
    """Run fn() on a worker thread; done(result, error) back on the GTK main loop."""
    def work():
        try:
            res, err = fn(), None
        except Exception as e:  # ClientError, ValueError, socket trouble
            res, err = None, e
        if done:
            GLib.idle_add(lambda: (done(res, err), False)[1])
    threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- drawing widgets ----------------
class Sparkline(Gtk.DrawingArea):
    def __init__(self, height=36, width=0):
        super().__init__(content_height=height, hexpand=True)
        if width:
            self.set_content_width(width)
        self.values, self.color = [], rgba("#3584e4")
        self.set_draw_func(self.draw)

    def set_data(self, values, color):
        self.values, self.color = list(values), color
        self.queue_draw()

    def draw(self, area, cr, w, h):
        v = self.values
        if len(v) < 2:
            return
        lo, hi = min(v), max(v)
        span = max(hi - lo, abs(hi) * 0.04, 1.0)
        mid = (hi + lo) / 2
        lo, hi = mid - span / 2 - span * 0.15, mid + span / 2 + span * 0.15
        n = HISTORY - 1
        pts = [(w * (n - (len(v) - 1 - i)) / n, h - 2 - (h - 4) * (x - lo) / (hi - lo)) for i, x in enumerate(v)]
        cr.move_to(pts[0][0], h)
        for x, y in pts:
            cr.line_to(x, y)
        cr.line_to(pts[-1][0], h)
        cr.close_path()
        g = cairo.LinearGradient(0, 0, 0, h)
        g.add_color_stop_rgba(0, self.color.red, self.color.green, self.color.blue, 0.28)
        g.add_color_stop_rgba(1, self.color.red, self.color.green, self.color.blue, 0.0)
        cr.set_source(g)
        cr.fill()
        cr.set_line_width(2)
        cr.set_line_join(1)
        set_src(cr, self.color)
        cr.move_to(*pts[0])
        for p in pts[1:]:
            cr.line_to(*p)
        cr.stroke()


class Gauge(Gtk.DrawingArea):
    """Ring gauge 0-100 %."""

    def __init__(self, size=88):
        super().__init__(content_width=size, content_height=size)
        self.value, self.color = None, rgba("#3584e4")
        self.set_draw_func(self.draw)

    def set_value(self, v, color):
        self.value, self.color = v, color
        self.queue_draw()

    def draw(self, area, cr, w, h):
        r = min(w, h) / 2 - 7
        cx, cy = w / 2, h / 2
        start, sweep = math.pi * 0.75, math.pi * 1.5
        cr.set_line_width(9)
        cr.set_line_cap(1)
        set_src(cr, self.get_color(), 0.1)
        cr.arc(cx, cy, r, start, start + sweep)
        cr.stroke()
        if self.value is not None:
            set_src(cr, self.color)
            cr.arc(cx, cy, r, start, start + sweep * max(0.001, min(self.value, 100)) / 100)
            cr.stroke()
        if self.value is None:
            text(self, cr, "Auto", cx, cy, "center", "middle", alpha=0.8, size=11, bold=True)
            return
        text(self, cr, "%d" % round(self.value), cx, cy - 2, "center", "middle", alpha=0.95, size=15, bold=True)
        text(self, cr, "%", cx, cy + 15, "center", "middle", alpha=0.5, size=8)


class HistoryChart(Gtk.DrawingArea):
    """Multi-series temperature history with grid, labels and hover readout."""

    def __init__(self):
        super().__init__(content_height=300, hexpand=True)
        self.series = []        # [(name, hexcolor, [values])]
        self.hover = None
        self.set_draw_func(self.draw)
        m = Gtk.EventControllerMotion()
        m.connect("motion", lambda c, x, y: self._hover(x))
        m.connect("leave", lambda c: self._hover(None))
        self.add_controller(m)

    def _hover(self, x):
        self.hover = x
        self.queue_draw()

    def set_series(self, series):
        self.series = series
        self.queue_draw()

    def draw(self, area, cr, w, h):
        allv = [v for _, _, vals in self.series for v in vals]
        if not allv:
            text(self, cr, "Collecting data…", w / 2, h / 2, "center", "middle")
            return
        lo = math.floor((min(allv) - 3) / 10) * 10
        hi = math.ceil((max(allv) + 3) / 10) * 10
        L, R, T, B = 40, 10, 8, 22
        pw, ph = w - L - R, h - T - B
        X = lambda i, n: L + pw * (HISTORY - 1 - (n - 1 - i)) / (HISTORY - 1)
        Y = lambda v: T + ph * (1 - (v - lo) / max(hi - lo, 1))
        fg = self.get_color()
        cr.set_line_width(1)
        step = 10 if hi - lo <= 60 else 20
        t = lo
        while t <= hi:
            set_src(cr, fg, 0.07)
            cr.move_to(L, round(Y(t)) + 0.5)
            cr.line_to(w - R, round(Y(t)) + 0.5)
            cr.stroke()
            text(self, cr, "%d°" % t, L - 8, Y(t), "right", "middle", alpha=0.45, size=8)
            t += step
        for frac, lab in ((0, "−5 min"), (0.5, "−2.5 min"), (1, "now")):
            text(self, cr, lab, L + pw * frac, h - 4, "left" if frac == 0 else "right" if frac == 1 else "center",
                 "bottom", alpha=0.4, size=8)
        for name, col, vals in self.series:
            if len(vals) < 2:
                continue
            c = rgba(col)
            cr.set_line_width(2.2)
            set_src(cr, c)
            n = len(vals)
            cr.move_to(X(0, n), Y(vals[0]))
            for i, v in enumerate(vals[1:], 1):
                cr.line_to(X(i, n), Y(v))
            cr.stroke()
        if self.hover is not None and L <= self.hover <= w - R:
            set_src(cr, fg, 0.25)
            cr.move_to(round(self.hover) + 0.5, T)
            cr.line_to(round(self.hover) + 0.5, T + ph)
            cr.stroke()
            ago = (1 - (self.hover - L) / pw) * (HISTORY - 1) * POLL_S
            lines = []
            for name, col, vals in self.series:
                i = len(vals) - 1 - round(ago / POLL_S)
                if 0 <= i < len(vals):
                    lines.append((col, "%s  %.1f °C" % (name, vals[i])))
            if lines:
                bw, bh = 170, 16 * len(lines) + 26
                bx = self.hover + 12 if self.hover + 12 + bw < w else self.hover - 12 - bw
                cr.rectangle(bx, T + 4, bw, bh)
                set_src(cr, rgba("#000000"), 0.55)
                cr.fill()
                text(self, cr, "%ds ago" % round(ago) if ago > 1 else "now", bx + 10, T + 9, alpha=0.6, size=8)
                for k, (col, s) in enumerate(lines):
                    set_src(cr, rgba(col))
                    cr.arc(bx + 14, T + 33 + 16 * k, 4, 0, 2 * math.pi)
                    cr.fill()
                    lay = self.create_pango_layout(s)
                    cr.set_source_rgba(1, 1, 1, 0.92)
                    cr.move_to(bx + 24, T + 25 + 16 * k)
                    PangoCairo.show_layout(cr, lay)


class CurveEditor(Gtk.DrawingArea):
    """Drag points to shape the curve; double-click adds a point, right-click removes one.
    Points stay ordered and never let duty drop as temperature rises."""

    def __init__(self, on_change):
        super().__init__(content_height=280, hexpand=True, focusable=True)
        self.points, self.temp, self.on_change = [], None, on_change
        self.drag = self.hover = None
        self.set_draw_func(self.draw)
        d = Gtk.GestureDrag()
        d.connect("drag-begin", self._begin)
        d.connect("drag-update", self._update)
        d.connect("drag-end", lambda *a: self._end())
        self.add_controller(d)
        c = Gtk.GestureClick(button=0)
        c.connect("pressed", self._click)
        self.add_controller(c)
        m = Gtk.EventControllerMotion()
        m.connect("motion", lambda c_, x, y: self._motion(x, y))
        m.connect("leave", lambda c_: self._motion(None, None))
        self.add_controller(m)

    # geometry
    L, R, T, B = 44, 14, 12, 28

    def _xy(self, t, d):
        w, h = self.get_width(), self.get_height()
        return (self.L + (w - self.L - self.R) * (t - T_MIN) / (T_MAX - T_MIN),
                self.T + (h - self.T - self.B) * (1 - d / 100))

    def _td(self, x, y):
        w, h = self.get_width(), self.get_height()
        t = T_MIN + (x - self.L) / max(w - self.L - self.R, 1) * (T_MAX - T_MIN)
        d = 100 * (1 - (y - self.T) / max(h - self.T - self.B, 1))
        return t, d

    def _near(self, x, y):
        for i, (t, d) in enumerate(self.points):
            px, py = self._xy(t, d)
            if (px - x) ** 2 + (py - y) ** 2 < 14 ** 2:
                return i
        return None

    def set_points(self, pts):
        self.points = [list(p) for p in pts]
        self.queue_draw()

    def set_temp(self, t):
        self.temp = t
        self.queue_draw()

    def _begin(self, g, x, y):
        self.drag = self._near(x, y)
        self.origin = (x, y)
        if self.drag is not None:
            self.grab_focus()

    def _update(self, g, dx, dy):
        if self.drag is None:
            return
        i = self.drag
        t, d = self._td(self.origin[0] + dx, self.origin[1] + dy)
        lo_t = self.points[i - 1][0] + 1 if i else T_MIN
        hi_t = self.points[i + 1][0] - 1 if i + 1 < len(self.points) else T_MAX
        lo_d = self.points[i - 1][1] if i else 0
        hi_d = self.points[i + 1][1] if i + 1 < len(self.points) else 100
        self.points[i] = [round(min(max(t, lo_t), hi_t)), round(min(max(d, lo_d), hi_d))]
        self.queue_draw()
        self.on_change(self.points)

    def _end(self):
        self.drag = None

    def _click(self, g, n, x, y):
        btn = g.get_current_button()
        i = self._near(x, y)
        if btn == 3 and i is not None and len(self.points) > 2:
            del self.points[i]
        elif btn == 1 and n == 2 and i is None and len(self.points) < MAX_POINTS:
            t, d = self._td(x, y)
            t = round(min(max(t, T_MIN), T_MAX))
            if any(abs(p[0] - t) < 1 for p in self.points):
                return
            self.points.append([t, round(duty_for(sorted((a, b) for a, b in self.points), t))])
            self.points.sort()
        else:
            return
        self.queue_draw()
        self.on_change(self.points)

    def _motion(self, x, y):
        h = None if x is None else self._near(x, y)
        if h != self.hover:
            self.hover = h
            self.set_cursor(Gdk.Cursor.new_from_name("grab" if h is not None else "default"))
            self.queue_draw()

    def draw(self, area, cr, w, h):
        fg, acc = self.get_color(), accent()
        L, R, T, B = self.L, self.R, self.T, self.B
        cr.set_line_width(1)
        for t in range(T_MIN, T_MAX + 1, 10):
            x, _ = self._xy(t, 0)
            set_src(cr, fg, 0.06)
            cr.move_to(round(x) + 0.5, T)
            cr.line_to(round(x) + 0.5, h - B)
            cr.stroke()
            text(self, cr, "%d°" % t, x, h - B + 6, "center", "top", alpha=0.45, size=8)
        for d in range(0, 101, 25):
            _, y = self._xy(T_MIN, d)
            set_src(cr, fg, 0.06)
            cr.move_to(L, round(y) + 0.5)
            cr.line_to(w - R, round(y) + 0.5)
            cr.stroke()
            text(self, cr, "%d%%" % d, L - 8, y, "right", "middle", alpha=0.45, size=8)
        # full-speed deadline
        x95, _ = self._xy(FULL_SPEED_BY, 0)
        set_src(cr, rgba("#e01b24"), 0.08)
        cr.rectangle(x95, T, w - R - x95, h - T - B)
        cr.fill()
        if len(self.points) < 2:
            return
        pts = sorted(self.points)
        line = [self._xy(T_MIN, duty_for(pts, T_MIN))] + [self._xy(t, d) for t, d in pts] + \
               [self._xy(T_MAX, duty_for(pts, T_MAX))]
        cr.move_to(line[0][0], h - B)
        for p in line:
            cr.line_to(*p)
        cr.line_to(line[-1][0], h - B)
        cr.close_path()
        g = cairo.LinearGradient(0, T, 0, h - B)
        g.add_color_stop_rgba(0, acc.red, acc.green, acc.blue, 0.30)
        g.add_color_stop_rgba(1, acc.red, acc.green, acc.blue, 0.02)
        cr.set_source(g)
        cr.fill()
        cr.set_line_width(2.5)
        cr.set_line_join(1)
        set_src(cr, acc)
        cr.move_to(*line[0])
        for p in line[1:]:
            cr.line_to(*p)
        cr.stroke()
        for i, (t, d) in enumerate(self.points):
            x, y = self._xy(t, d)
            big = i in (self.hover, self.drag)
            cr.arc(x, y, 8 if big else 6, 0, 2 * math.pi)
            cr.set_source_rgba(1, 1, 1, 1)
            cr.fill_preserve()
            set_src(cr, acc)
            cr.set_line_width(3)
            cr.stroke()
            if big:
                text(self, cr, "%d° → %d%%" % (t, d), x, y - 14, "center", "bottom", alpha=0.9, size=9, bold=True)
        if self.temp is not None:
            d = duty_for(pts, self.temp)
            x, y = self._xy(min(max(self.temp, T_MIN), T_MAX), d)
            c = rgba(temp_hex(self.temp))
            set_src(cr, c, 0.25)
            cr.arc(x, y, 13, 0, 2 * math.pi)
            cr.fill()
            set_src(cr, c)
            cr.arc(x, y, 6, 0, 2 * math.pi)
            cr.fill()
            set_src(cr, c, 0.5)
            cr.set_dash([3, 4])
            cr.set_line_width(1)
            cr.move_to(x, y)
            cr.line_to(x, h - B)
            cr.stroke()
            cr.set_dash([])


# ---------------------------------------------------------------- composite widgets --------------
def card(css, orientation=Gtk.Orientation.VERTICAL, spacing=10):
    b = Gtk.Box(orientation=orientation, spacing=spacing)
    b.add_css_class("card")
    b.add_css_class(css)
    return b


def pill(label, kind="accent"):
    lab = Gtk.Label(label=label, valign=Gtk.Align.CENTER)
    lab.add_css_class("badge")
    lab.add_css_class(kind)
    return lab


class MetricTile(Gtk.Box):
    def __init__(self, caption, unit):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.add_css_class("card")
        self.add_css_class("metric-tile")
        self.unit = unit
        self.caption = Gtk.Label(label=caption.upper(), xalign=0)
        self.caption.add_css_class("metric-caption")
        row = Gtk.Box(spacing=6)
        self.value = Gtk.Label(label="—", xalign=0)
        self.value.add_css_class("metric-value")
        u = Gtk.Label(label=unit, xalign=0, valign=Gtk.Align.BASELINE_FILL)
        u.add_css_class("metric-unit")
        row.append(self.value)
        row.append(u)
        self.sub = Gtk.Label(label=" ", xalign=0)
        self.sub.add_css_class("metric-sub")
        self.spark = Sparkline(40)
        for wdg in (self.caption, row, self.sub, self.spark):
            self.append(wdg)

    def update(self, values, sub, color_hex):
        v = values[-1] if values else None
        self.value.set_label("—" if v is None else ("%.1f" % v if self.unit == "°C" else "{:,}".format(int(v))))
        self.sub.set_label(sub)
        self.spark.set_data(values, rgba(color_hex))


class FanCard(Gtk.Box):
    def __init__(self):
        super().__init__(spacing=16)
        self.add_css_class("card")
        self.add_css_class("fan-card")
        self.gauge = Gauge()
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER, hexpand=True)
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("section-title")
        self.sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.sub.add_css_class("dim-label")
        self.badges = Gtk.Box(spacing=6)
        for wdg in (self.title, self.sub, self.badges):
            info.append(wdg)
        self.append(self.gauge)
        self.append(info)

    def update(self, st, rule, rpm):
        self.title.set_label(fan_name(st, rule["fan"]))
        dev = rule["fan"].split(":")[0]
        bits = [device_name(st, dev)]
        if rpm:
            bits.append("{:,} rpm".format(rpm))
        self.sub.set_label("  ·  ".join(bits))
        d = rule["duty"]
        self.gauge.set_value(d, accent() if d is None or d < 85 else rgba("#ff7800"))
        child = self.badges.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.badges.remove(child)
            child = nxt
        if rule.get("error"):
            self.badges.append(pill("Error", "bad"))
            self.set_tooltip_text(rule["error"])
        elif rule["mode"] == "curve":
            self.badges.append(pill("Curve · " + nice_name(st, rule["sensor"]), "accent"))
            if rule.get("hardware"):
                self.badges.append(pill("On cooler", "ok"))
        elif rule["mode"] == "duty":
            self.badges.append(pill("Fixed", "warn"))
        else:
            self.badges.append(pill("Firmware", "ok"))


class CurveCard(Gtk.Box):
    def __init__(self, app, rule):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add_css_class("card")
        self.add_css_class("curve-card")
        self.app, self.fan, self.saved = app, rule["fan"], [list(p) for p in rule["curve"]]
        head = Gtk.Box(spacing=10)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.title = Gtk.Label(xalign=0)
        self.title.add_css_class("title-3")
        self.sub = Gtk.Label(xalign=0)
        self.sub.add_css_class("dim-label")
        titles.append(self.title)
        titles.append(self.sub)
        head.append(titles)
        self.duty = Gtk.Label(valign=Gtk.Align.CENTER)
        self.duty.add_css_class("duty-big")
        head.append(self.duty)
        self.append(head)

        tools = Gtk.Box(spacing=8)
        presets = Gtk.Box(spacing=0)
        presets.add_css_class("linked")
        for name, pts in PRESETS.items():
            b = Gtk.Button(label=name)
            b.connect("clicked", lambda _b, p=pts: self._preset(p))
            presets.append(b)
        tools.append(presets)
        tools.append(Gtk.Box(hexpand=True))
        self.revert = Gtk.Button(label="Revert", sensitive=False)
        self.revert.connect("clicked", lambda *_: self._set(self.saved, dirty=False))
        self.apply = Gtk.Button(label="Apply", sensitive=False)
        self.apply.add_css_class("suggested-action")
        self.apply.connect("clicked", lambda *_: self._apply())
        tools.append(self.revert)
        tools.append(self.apply)
        self.append(tools)

        self.editor = CurveEditor(self._changed)
        self.append(self.editor)
        self.hint = Gtk.Label(xalign=0, wrap=True, label=HINT)
        self.hint.add_css_class("hint")
        self.append(self.hint)
        self.editor.set_points(self.saved)

    def _preset(self, pts):
        self._set([list(p) for p in pts], dirty=True)

    def _set(self, pts, dirty):
        self.editor.set_points(pts)
        self._changed(self.editor.points, dirty)

    def _changed(self, pts, dirty=True):
        try:
            validate(pts)
            ok, msg = True, None
        except ValueError as e:
            ok, msg = False, str(e)
        self.apply.set_sensitive(dirty and ok)
        self.revert.set_sensitive(dirty)
        if msg:
            self.hint.set_label("⚠  " + msg[0].upper() + msg[1:])
            self.hint.remove_css_class("hint")
            self.hint.add_css_class("error")
        else:
            self.hint.set_label(HINT)
            self.hint.remove_css_class("error")
            self.hint.add_css_class("hint")

    def _apply(self):
        pts = [list(p) for p in self.editor.points]
        self.apply.set_sensitive(False)

        def done(_res, err):
            if err:
                self.app.toast("Couldn't apply: %s" % err)
                self.apply.set_sensitive(True)
            else:
                self.saved = pts
                self.revert.set_sensitive(False)
                self.app.toast("Curve saved for %s" % self.title.get_label())
        run_async(lambda: request("set_curve", self.app.sock, profile=self.app.profile, fan=self.fan, curve=pts), done)

    def update(self, st, rule):
        self.title.set_label(fan_name(st, rule["fan"]))
        t = rule["temp"]
        where = "inside the cooler" if rule.get("hardware") else "by aiocoold"
        self.sub.set_label("Follows %s%s · runs %s" % (
            nice_name(st, rule["sensor"]), "" if t is None else " (%.1f °C)" % t, where))
        self.duty.set_label("—" if rule["duty"] is None else "%d%%" % round(rule["duty"]))
        self.editor.set_temp(t)
        if not self.revert.get_sensitive():  # not editing: follow the daemon (e.g. edited elsewhere)
            cur = [list(p) for p in rule["curve"]]
            if cur != self.saved:
                self.saved = cur
                self.editor.set_points(cur)


# ---------------------------------------------------------------- pages --------------------------
def scrolled(child, max_width=1240):
    clamp = Adw.Clamp(maximum_size=max_width, tightening_threshold=900, child=child)
    clamp.set_margin_top(18)
    clamp.set_margin_bottom(24)
    clamp.set_margin_start(18)
    clamp.set_margin_end(18)
    return Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=clamp, vexpand=True)


def heading(title, subtitle=None):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=10)
    t = Gtk.Label(label=title, xalign=0)
    t.add_css_class("title-4")
    b.append(t)
    if subtitle:
        s = Gtk.Label(label=subtitle, xalign=0)
        s.add_css_class("dim-label")
        b.append(s)
    return b


class Window(Adw.ApplicationWindow):
    def __init__(self, app, sock):
        super().__init__(application=app, title="aiocool", default_width=1220, default_height=840)
        self.set_size_request(360, 480)
        self.sock, self.profile, self.st = sock, None, None
        self.hist = collections.defaultdict(lambda: collections.deque(maxlen=HISTORY))
        self.layout_key = None
        self.fan_cards, self.curve_cards, self.sensor_rows = {}, {}, {}

        self.stack = Adw.ViewStack()
        self.overview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.cooling_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.sensors_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.stack.add_titled_with_icon(scrolled(self.overview_box), "overview", "Overview", "speedometer-symbolic")
        self.stack.add_titled_with_icon(scrolled(self.cooling_box, 1000), "cooling", "Cooling", "weather-windy-symbolic")
        self.stack.add_titled_with_icon(scrolled(self.sensors_box, 900), "sensors", "Sensors",
                                        "utilities-system-monitor-symbolic")

        self.offline = Adw.StatusPage(icon_name="network-offline-symbolic", title="Can't reach aiocoold",
                                      description="Starting up…")
        retry = Gtk.Button(label="Try again", halign=Gtk.Align.CENTER)
        retry.add_css_class("pill")
        retry.add_css_class("suggested-action")
        retry.connect("clicked", lambda *_: self.poll_once())
        self.offline.set_child(retry)
        self.main = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.main.add_named(self.stack, "app")
        self.main.add_named(self.offline, "offline")
        self.main.set_visible_child_name("offline")

        header = Adw.HeaderBar()
        self.switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(self.switcher)
        self.profiles = Adw.ToggleGroup()
        self.profiles.add_css_class("round")
        self.profiles.set_tooltip_text("Cooling profile")
        self._profile_names = ()
        self.profiles.connect("notify::active-name", self._profile_clicked)
        header.pack_start(self.profiles)
        menu = Gio.Menu()
        menu.append("Keyboard Shortcuts", "app.shortcuts")
        menu.append("About aiocool", "app.about")
        menu.append("Quit", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                       tooltip_text="Main menu"))

        self.banner = Adw.Banner()
        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        tv = Adw.ToolbarView()
        tv.add_top_bar(header)
        tv.add_top_bar(self.banner)
        tv.set_content(self.main)
        tv.add_bottom_bar(self.switcher_bar)
        self.toasts = Adw.ToastOverlay(child=tv)
        self.set_content(self.toasts)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        bp.add_setter(self.switcher_bar, "reveal", True)
        bp.add_setter(self.switcher, "visible", False)
        self.add_breakpoint(bp)

        self._ignore_toggle = False
        self._seeded = False
        self.poll_once()
        GLib.timeout_add_seconds(POLL_S, self.poll_once)

    # ---- data -----------------------------------------------------------------------------------
    def toast(self, msg):
        self.toasts.add_toast(Adw.Toast(title=msg, timeout=3))

    def poll_once(self):
        def done(st, err):
            if err:
                self.offline.set_description(str(err))
                self.main.set_visible_child_name("offline")
            else:
                self.render(st)
                self.main.set_visible_child_name("app")

        def fetch():
            if not self._seeded:  # open with the daemon's last 5 minutes instead of empty graphs
                try:
                    for k, vals in request("history", self.sock, timeout=4)["series"].items():
                        self.hist[k].extend(vals)
                except ClientError:
                    pass  # older daemon without history: graphs simply fill as data arrives
                self._seeded = True
                return request("status", self.sock, timeout=4) | {"_seeded": True}
            return request("status", self.sock, timeout=4)
        run_async(fetch, done)
        return True

    def _profile_clicked(self, group, _pspec):
        name = group.get_active_name()
        if self._ignore_toggle or not name or name == self.profile:
            return

        def done(st, err):
            if err:
                self.toast("Couldn't switch profile: %s" % err)
                self._sync_profiles(self.profile)
            else:
                self.toast("Profile: %s" % name.capitalize())
                self.render(st)
        run_async(lambda: request("profile", self.sock, name=name), done)

    def _sync_profiles(self, active):
        self._ignore_toggle = True
        self.profiles.set_active_name(active)
        self._ignore_toggle = False

    # ---- rendering ------------------------------------------------------------------------------
    def render(self, st):
        self.st = st
        if not st.get("_seeded"):  # the seeded history already ends with this sample
            for k, v in list(st["temps"].items()) + list(st["rpms"].items()):
                self.hist[k].append(v)
        names = tuple(st["profiles"])
        if names != self._profile_names:
            self._profile_names = names
            self.profiles.remove_all()
            for p in names:
                self.profiles.add(Adw.Toggle(name=p, label=p.capitalize()))
        self.profile = st["profile"]
        self._sync_profiles(self.profile)

        bad = ["%s: %s" % (device_name(st, n), d["error"]) for n, d in st["devices"].items() if not d["online"]]
        self.banner.set_title("Device offline — " + "; ".join(bad) if bad else "")
        self.banner.set_revealed(bool(bad))

        temps = {k: v for k, v in st["temps"].items() if v}
        rpms = {k: v for k, v in st["rpms"].items() if v}
        key = (st["profile"], tuple(sorted(temps)), tuple(sorted(rpms)), tuple((r["fan"], r["mode"]) for r in st["rules"]))
        if key != self.layout_key:
            self.layout_key = key
            self._build(st, temps, rpms)
        self._update(st, temps, rpms)

    def _pick(self, st, temps):
        cpu = next((k for k in temps if st["info"].get(k + "_label") == "Tctl"), None) or \
            next((k for k in temps if "cpu" in (st["info"].get(k + "_label", "") + k).lower()), None)
        liquid = next((k for k in temps if "liquid" in k), None)
        return cpu, liquid

    def _clear(self, box):
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _build(self, st, temps, rpms):
        for b in (self.overview_box, self.cooling_box, self.sensors_box):
            self._clear(b)
        cpu, liquid = self._pick(st, temps)
        pump = next((k for k in rpms if "pump" in k and not k.startswith("board")), None)
        fans = [k for k in rpms if k.split(":")[0] == (liquid or "").split(":")[0] and "fan" in k]

        # Overview: tiles
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=14,
                           row_spacing=14, min_children_per_line=1, max_children_per_line=4)
        self.tiles = []
        if cpu:
            self.tiles.append(("cpu", cpu, MetricTile("CPU", "°C")))
        if liquid:
            self.tiles.append(("liquid", liquid, MetricTile("Coolant", "°C")))
        if pump:
            self.tiles.append(("pump", pump, MetricTile("Pump", "rpm")))
        if fans:
            self.tiles.append(("fans", fans, MetricTile("Radiator fans", "rpm")))
        if not self.tiles:  # unknown hardware: show the hottest sensors
            for k in sorted(temps, key=temps.get, reverse=True)[:4]:
                self.tiles.append(("temp", k, MetricTile(nice_name(st, k), "°C")))
        for _, _, tile in self.tiles:
            flow.append(tile)
        self.overview_box.append(flow)

        chart_card = card("chart-card")
        top = Gtk.Box(spacing=12)
        top.append(Gtk.Label(label="Temperature history", xalign=0, hexpand=True, css_classes=["section-title"]))
        self.legend = Gtk.Box(spacing=14)
        top.append(self.legend)
        chart_card.append(top)
        self.chart = HistoryChart()
        chart_card.append(self.chart)
        self.overview_box.append(chart_card)
        wanted = [k for k in (cpu, liquid) if k]
        for lab in ("VRM", "System", "PCH", "GPU", "Tccd1"):
            k = next((k for k in temps if st["info"].get(k + "_label", "").startswith(lab)), None)
            if k and k not in wanted:
                wanted.append(k)
        self.chart_keys = wanted[:5] or sorted(temps)[:5]
        for i, k in enumerate(self.chart_keys):
            item = Gtk.Box(spacing=6)
            dot = Gtk.Box(valign=Gtk.Align.CENTER)
            dot.add_css_class("legend-dot")
            dot.add_css_class("dot-%d" % (i % len(PALETTE)))
            item.append(dot)
            item.append(Gtk.Label(label=nice_name(st, k), css_classes=["caption"]))
            self.legend.append(item)

        self.overview_box.append(heading("Fans", "What every managed fan is doing right now"))
        fan_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=14,
                               row_spacing=14, min_children_per_line=1, max_children_per_line=3)
        self.fan_cards = {}
        for r in st["rules"]:
            fc = FanCard()
            fan_flow.append(fc)
            self.fan_cards[r["fan"]] = fc
        self.overview_box.append(fan_flow)

        # Cooling
        self.curve_cards = {}
        curves = [r for r in st["rules"] if r["mode"] == "curve"]
        self.cooling_box.append(heading("Fan curves — %s profile" % st["profile"].capitalize(),
                                        "Changes apply instantly and are kept across restarts."))
        for r in curves:
            cc = CurveCard(self, r)
            self.cooling_box.append(cc)
            self.curve_cards[r["fan"]] = cc
        others = [r for r in st["rules"] if r["mode"] != "curve"]
        if others:
            grp = Adw.PreferencesGroup(title="Other fans",
                                       description="Fixed or firmware-controlled in this profile")
            for r in others:
                row = Adw.ActionRow(title=fan_name(st, r["fan"]), subtitle=device_name(st, r["fan"].split(":")[0]))
                row.add_suffix(pill("Fixed %d%%" % r["duty"] if r["mode"] == "duty" else "Firmware",
                                    "warn" if r["mode"] == "duty" else "ok"))
                grp.add(row)
            self.cooling_box.append(grp)
        if not curves and not others:
            self.cooling_box.append(Adw.StatusPage(icon_name="weather-windy-symbolic", title="No fans managed",
                                                   description="Add fan rules to this profile in the config file."))

        # Sensors
        self.sensor_rows = {}
        for dev in st["devices"]:
            keys = sorted(k for k in list(temps) + list(rpms) if k.split(":")[0] == dev)
            grp = Adw.PreferencesGroup(title=device_name(st, dev))
            d = st["devices"][dev]
            grp.set_header_suffix(pill("Online", "ok") if d["online"] else pill("Offline", "bad"))
            for k in keys:
                row = Adw.ActionRow(title=nice_name(st, k), subtitle=k)
                spark = Sparkline(26, 120)
                spark.set_valign(Gtk.Align.CENTER)
                spark.set_hexpand(False)
                val = Gtk.Label(width_chars=9, xalign=1, css_classes=["value-cell"])
                row.add_suffix(spark)
                row.add_suffix(val)
                grp.add(row)
                self.sensor_rows[k] = (spark, val)
            if not keys:
                grp.add(Adw.ActionRow(title="No readings", subtitle=d.get("error") or ""))
            self.sensors_box.append(grp)

    def _update(self, st, temps, rpms):
        for kind, k, tile in self.tiles:
            if kind == "fans":
                vals = [sum(x) / len(x) for x in zip(*[list(self.hist[f])[-len(self.hist[k[0]]):] for f in k])]
                tile.update(vals, " · ".join("{:,}".format(rpms.get(f, 0)) for f in k) + " rpm each", "#3584e4")
            elif kind == "pump":
                mode = next((v for kk, v in st["info"].items() if kk.endswith("pump_mode")), "")
                tile.update(list(self.hist[k]), ("Mode: %s" % mode.capitalize()) if mode else "Pump speed", "#26a1a2")
            else:
                vals = list(self.hist[k])
                lo, hi = (min(vals), max(vals)) if vals else (0, 0)
                tile.update(vals, "5-min range %.0f–%.0f °C" % (lo, hi), temp_hex(vals[-1] if vals else None))
        self.chart.set_series([(nice_name(st, k), PALETTE[i % len(PALETTE)], list(self.hist[k]))
                               for i, k in enumerate(self.chart_keys)])
        for r in st["rules"]:
            dev, _, ch = r["fan"].partition(":")
            rpm = None
            if ch.startswith("pwm"):
                rpm = rpms.get("%s:fan%s" % (dev, ch[3:]))
            else:
                fan_rpms = [v for kk, v in rpms.items() if kk.startswith(dev + ":") and "fan" in kk]
                rpm = round(sum(fan_rpms) / len(fan_rpms)) if fan_rpms else None
            if r["fan"] in self.fan_cards:
                self.fan_cards[r["fan"]].update(st, r, rpm)
            if r["fan"] in self.curve_cards:
                self.curve_cards[r["fan"]].update(st, r)
        for k, (spark, val) in self.sensor_rows.items():
            v = st["temps"].get(k, st["rpms"].get(k))
            is_t = k in st["temps"]
            spark.set_data(list(self.hist[k]), rgba(temp_hex(v) if is_t else "#3584e4"))
            val.set_label("—" if v is None else ("%.1f °C" % v if is_t else "{:,} rpm".format(v)))


# ---------------------------------------------------------------- application --------------------
class App(Adw.Application):
    def __init__(self, sock, page=None):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.sock, self.page = sock, page
        self.connect("activate", self._activate)

    def _action(self, name, cb, accels=()):
        a = Gio.SimpleAction.new(name, None)
        a.connect("activate", lambda *_: cb())
        self.add_action(a)
        if accels:
            self.set_accels_for_action("app." + name, list(accels))

    def _activate(self, *_):
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.PREFER_DARK)
        prov = Gtk.CssProvider()
        prov.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.win = Window(self, self.sock)
        self._action("quit", self.quit, ["<Ctrl>q", "<Ctrl>w"])
        self._action("about", self._about)
        self._action("shortcuts", self._shortcuts, ["<Ctrl>question"])
        for i, page in enumerate(("overview", "cooling", "sensors"), 1):
            self._action("page%d" % i, lambda p=page: self.win.stack.set_visible_child_name(p), ["<Alt>%d" % i])
        self._action("refresh", self.win.poll_once, ["F5", "<Ctrl>r"])
        if self.page in ("overview", "cooling", "sensors"):
            self.win.stack.set_visible_child_name(self.page)
        self.win.present()

    def _about(self):
        Adw.AboutDialog(application_name="aiocool", application_icon=APP_ID, version=__version__,
                        developer_name="aiocool contributors", license_type=Gtk.License.GPL_3_0,
                        comments="AIO liquid cooler and fan control for Linux and the BSDs.",
                        website="https://github.com/liquidctl/liquidctl").present(self.win)

    def _shortcuts(self):
        dlg = Adw.Dialog(title="Keyboard Shortcuts", content_width=380)
        grp = Adw.PreferencesGroup(margin_top=12, margin_bottom=18, margin_start=18, margin_end=18)
        for keys, what in (("Alt+1 / 2 / 3", "Overview · Cooling · Sensors"), ("F5 or Ctrl+R", "Refresh now"),
                           ("Ctrl+?", "This window"), ("Ctrl+Q", "Quit")):
            row = Adw.ActionRow(title=what)
            row.add_suffix(Gtk.Label(label=keys, css_classes=["dim-label", "monospace"]))
            grp.add(row)
        tv = Adw.ToolbarView(content=grp)
        tv.add_top_bar(Adw.HeaderBar())
        dlg.set_child(tv)
        dlg.present(self.win)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    opt = lambda name, default=None: argv[argv.index(name) + 1] if name in argv[:-1] else default
    return App(opt("--socket", DEFAULT_SOCKET), opt("--page")).run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())
