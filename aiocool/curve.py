"""Fan curves: a list of (temperature °C, duty %) points, linearly interpolated."""
import math

FULL_SPEED_BY = 95.0  # every curve must reach 100 % at or below this temperature


def validate(points):
    """Return points as a sorted list of (float, float) tuples, or raise ValueError.
    Rules: at least 2 finite points, duty 0-100, distinct temperatures, duty never drops as it
    gets hotter, and full speed is reached by FULL_SPEED_BY °C - so no accepted curve (from the
    config, the CLI or a socket client) can leave a fan slow while the hardware cooks."""
    try:
        pts = sorted((float(t), float(d)) for t, d in points)
    except (TypeError, ValueError):
        raise ValueError("curve must be a list of [temperature, duty] pairs")
    if len(pts) < 2:
        raise ValueError("curve needs at least 2 points")
    if not all(math.isfinite(t) and math.isfinite(d) for t, d in pts):
        raise ValueError("curve values must be finite numbers")
    if pts[-1][1] != 100 or pts[-1][0] > FULL_SPEED_BY:
        raise ValueError("curve must end at 100%% duty at or below %g°C" % FULL_SPEED_BY)
    for i, (t, d) in enumerate(pts):
        if not 0 <= d <= 100:
            raise ValueError("duty %g%% out of range 0-100" % d)
        if i and t == pts[i - 1][0]:
            raise ValueError("duplicate temperature %g" % t)
        if i and d < pts[i - 1][1]:
            raise ValueError("duty must not decrease as temperature rises (%g°C)" % t)
    return pts


def duty_for(points, temp):
    """Duty % for temp; clamps to the first/last point outside the curve."""
    if temp <= points[0][0]:
        return points[0][1]
    for (t0, d0), (t1, d1) in zip(points, points[1:]):
        if temp <= t1:
            return d0 + (d1 - d0) * (temp - t0) / (t1 - t0)
    return points[-1][1]


def parse(text):
    """'30:30 40:45 50:100' -> validated points (CLI/GUI input format)."""
    pairs = []
    for p in text.replace(",", " ").split():
        t, sep, d = p.partition(":")
        if not sep:
            raise ValueError("use the form '30:30 40:45 50:100' (temperature:duty)")
        pairs.append((t, d))
    return validate(pairs)


def fmt(points):
    return " ".join("%g:%g" % (t, d) for t, d in points)
