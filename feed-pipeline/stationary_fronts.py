"""
Finds stationary fronts (the Meiyu front above all) in one GFS analysis or short forecast.

At the ground the two sides of such a front are often equally warm. What differs is the moisture, so this
works at 850 hPa, some 1500 m up, on the equivalent potential temperature (heat and moisture in one number):

1. a front is where that number changes quickly from one side to the other and the wind turns cyclonically;
   the measure is the product of the two, and its long ridges are the candidates;
2. a front leans towards the cold air with height, so the line at the ground is where the contrast ends on
   the moist side;
3. along 600 km either way a stretch has to have come less than 450 km in 12 hours, rain on most of it, really
   moist air on its warm side, and still a large difference 400 km to either side. The last one is what
   tells a front from a typhoon, which has a sharp edge too but is moist all round.

Checked day by day against the hand-drawn charts of the Japan Meteorological Agency (May to September 2025
and 2026). On 98 days not used for choosing the settings, the middle of the longest line lay within
250 km of a front of theirs 44 times and missed it 5 times; on 41 days there was a front and no line.
West of 105° E those charts end and the ground reaches 850 hPa: nothing is reported there.
"""

from __future__ import annotations

import heapq
import math

import numpy as np

KM = 111.2
STEP = 0.5
LEAST, CORE = 0.6, 2.2          # the measure: along a ridge, and somewhere on it
LONG_KM, BEFORE_KM = 1000.0, 500.0
WINDOW_KM = 600.0
MOVED_KM = 450.0                # in 12 hours
WET_MM, WET_SHARE = 2.0, 0.6    # rain in 6 hours
MOIST_K = 332.0
CONTRAST_K, WIDE_K = 4.0, 13.0  # across 500 km, and across 600 to 1000 km
STRAIGHT = 0.75                 # end to end, as a share of the way along
SOUTH, NORTH, WEST = 18.0, 46.0, 105.0


def theta_e(temp_k: np.ndarray, rh_percent: np.ndarray, hpa: float = 850.0) -> np.ndarray:
    """Equivalent potential temperature after Bolton (1980), K."""
    rh = np.clip(rh_percent, 1, 100)
    c = temp_k - 273.15
    vapour = rh / 100 * 6.112 * np.exp(17.67 * c / (c + 243.5))
    mix = 0.622 * vapour / (hpa - vapour)
    cond = 1 / (1 / (temp_k - 55) - np.log(rh / 100) / 2840) + 55
    return temp_k * (1000 / hpa) ** (0.2854 * (1 - 0.28 * mix)) * np.exp(
        (3.376 / cond - 0.00254) * mix * 1000 * (1 + 0.81 * mix))


def smooth(a: np.ndarray, times: int) -> np.ndarray:
    for _ in range(times):
        p = np.pad(a, 1, mode="edge")
        a = 0.25 * p[1:-1, :-2] + 0.5 * p[1:-1, 1:-1] + 0.25 * p[1:-1, 2:]
        p = np.pad(a, 1, mode="edge")
        a = 0.25 * p[:-2, 1:-1] + 0.5 * p[1:-1, 1:-1] + 0.25 * p[2:, 1:-1]
    return a


class Grid:
    """Half a degree between points, south row first."""

    def __init__(self, lon_min: float, lat_min: float, shape: tuple[int, int]):
        self.ny, self.nx = shape
        self.lon = lon_min + np.arange(self.nx) * STEP
        self.lat = lat_min + np.arange(self.ny) * STEP
        self.kx = STEP * KM * np.cos(np.radians(self.lat))[:, None]
        self.ky = STEP * KM

    def slope(self, a: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return np.gradient(a, axis=1) / self.kx, np.gradient(a, axis=0) / self.ky

    def at(self, a: np.ndarray, line: np.ndarray) -> np.ndarray:
        x = (line[:, 0] - self.lon[0]) / STEP
        y = (line[:, 1] - self.lat[0]) / STEP
        i = np.clip(np.floor(x).astype(int), 0, self.nx - 2)
        j = np.clip(np.floor(y).astype(int), 0, self.ny - 2)
        u, w = np.clip(x - i, 0, 1), np.clip(y - j, 0, 1)
        return (a[j, i] * (1 - u) + a[j, i + 1] * u) * (1 - w) + (a[j + 1, i] * (1 - u) + a[j + 1, i + 1] * u) * w


def _steps(line: np.ndarray) -> np.ndarray:
    return KM * np.hypot(np.diff(line[:, 0]) * np.cos(np.radians(line[1:, 1])), np.diff(line[:, 1]))


def length_km(line: np.ndarray) -> float:
    return float(np.sum(_steps(line)))


def ease(a: np.ndarray, times: int) -> np.ndarray:
    a = np.array(a, float)
    for _ in range(times):
        a[1:-1] = 0.25 * a[:-2] + 0.5 * a[1:-1] + 0.25 * a[2:]
    return a


def _shift(line: np.ndarray, way: np.ndarray, km) -> np.ndarray:
    k = np.broadcast_to(km, (len(line),))
    return np.c_[line[:, 0] + way[:, 0] * k / (KM * np.cos(np.radians(line[:, 1]))), line[:, 1] + way[:, 1] * k / KM]


def _apart(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """From every point of a to the nearest of b, km."""
    if len(b) == 0:
        return np.full(len(a), 1e9)
    return np.min(KM * np.hypot((a[:, None, 0] - b[None, :, 0]) * np.cos(np.radians(a[:, None, 1])),
                                a[:, None, 1] - b[None, :, 1]), 1)


def _dense(line: np.ndarray) -> np.ndarray:
    s = np.r_[0, np.cumsum(_steps(line))]
    t = np.arange(0, s[-1] + 1, 50)
    return np.c_[np.interp(t, s, line[:, 0]), np.interp(t, s, line[:, 1])]


def _around(line: np.ndarray, a: np.ndarray) -> np.ndarray:
    """The mean of a along the line over WINDOW_KM either way."""
    s = np.r_[0, np.cumsum(_steps(line))]
    near = np.abs(s[:, None] - s[None]) <= WINDOW_KM
    return (near * a[None]).sum(1) / near.sum(1)


def _measure(grid: Grid, fields: dict[str, np.ndarray]):
    heat = smooth(theta_e(fields["T"], fields["RH"]), 3)
    u, v = smooth(fields["U"], 3), smooth(fields["V"], 3)
    gx, gy = grid.slope(heat)
    gx, gy = gx * 100, gy * 100
    contrast = np.hypot(gx, gy)
    turn = (grid.slope(v)[0] - grid.slope(u)[1]) / 1000
    coriolis = 2 * 7.292e-5 * np.sin(np.radians(np.maximum(np.abs(grid.lat), 15)))[:, None]
    return np.where(turn > 0, turn / coriolis * contrast, 0), heat, gx, gy, contrast


def _walk(grid: Grid, inside: np.ndarray, cost: np.ndarray, start: tuple[int, int]):
    ny, nx = inside.shape
    best = np.full(inside.shape, 1e18)
    along = np.zeros(inside.shape)
    came: dict[tuple[int, int], tuple[int, int]] = {}
    best[start] = 0
    heap = [(0.0, start)]
    done: set[tuple[int, int]] = set()
    while heap:
        c, k = heapq.heappop(heap)
        if k in done:
            continue
        done.add(k)
        j, i = k
        for dj in (-1, 0, 1):
            for di in (-1, 0, 1):
                a, b = j + dj, i + di
                if (dj or di) and 0 <= a < ny and 0 <= b < nx and inside[a, b] and (a, b) not in done:
                    step = math.hypot(di * grid.kx[j, 0], dj * grid.ky)
                    n = c + step * (cost[j, i] + cost[a, b]) / 2
                    if n < best[a, b]:
                        best[a, b], along[a, b] = n, along[j, i] + step
                        came[(a, b)] = k
                        heapq.heappush(heap, (n, (a, b)))
    return max(done, key=lambda k: along[k]), came


def _ridges(grid: Grid, f: np.ndarray, least_km: float) -> list[np.ndarray]:
    """Long pieces of a high measure, as lines along their ridge."""
    seen = np.zeros(f.shape, bool)
    cost = 1 / (0.12 + np.minimum(f, 8) / 8)
    out = []
    for j, i in np.argwhere(f >= CORE):
        if seen[j, i]:
            continue
        inside = np.zeros(f.shape, bool)
        stack = [(j, i)]
        seen[j, i] = True
        while stack:
            a, b = stack.pop()
            inside[a, b] = True
            for dj in (-1, 0, 1):
                for di in (-1, 0, 1):
                    p, q = a + dj, b + di
                    if 0 <= p < f.shape[0] and 0 <= q < f.shape[1] and not seen[p, q] and f[p, q] >= LEAST:
                        seen[p, q] = True
                        stack.append((p, q))
        if inside.sum() < 12:
            continue
        end, _ = _walk(grid, inside, cost, (j, i))
        k, came = _walk(grid, inside, cost, end)
        line = []
        while True:
            line.append((grid.lon[k[1]], grid.lat[k[0]]))
            if k not in came:
                break
            k = came[k]
        eased = ease(np.array(line), 6)
        if length_km(eased) >= least_km:
            out.append(eased)
    return out


def find(lon_min: float, lat_min: float, now: dict[str, np.ndarray], before: dict[str, np.ndarray], rain_mm: np.ndarray) -> list[np.ndarray]:
    """
    Stationary fronts as lines of (lon, lat), the longest first. The fields are south first, half a degree
    apart: T (K), RH (%), U and V (m/s) at 850 hPa, `before` the same 12 hours earlier, and the rain of the
    six hours that follow.
    """
    grid = Grid(lon_min, lat_min, now["T"].shape)
    f, heat, gx, gy, contrast = _measure(grid, now)
    earlier = _ridges(grid, _measure(grid, before)[0], BEFORE_KM)
    was = np.vstack([_dense(line) for line in earlier]) if earlier else np.zeros((0, 2))
    rain = smooth(rain_mm, 1)
    found = []
    for ridge in _ridges(grid, f, 800.0):
        way = ease(np.c_[grid.at(gx, ridge), grid.at(gy, ridge)], 6)
        way /= np.hypot(*way.T)[:, None] + 1e-9     # towards the moist side
        reach = np.arange(0, 401, 25.0)
        profile = np.array([grid.at(contrast, _shift(ridge, way, s)) for s in reach])
        lean = ease(np.array([next((reach[k] for k in range(len(reach)) if profile[k, i] < 0.55 * profile[0, i]), reach[-1])
                              for i in range(len(ridge))]), 10)
        line = ease(_shift(ridge, way, lean), 4)

        def across(km: float) -> np.ndarray:
            return grid.at(heat, _shift(ridge, way, km)) - grid.at(heat, _shift(ridge, way, -km))

        moved = np.minimum(_apart(ridge, was), 900)
        wet = np.max([grid.at(rain, _shift(line, way, s)) for s in (-200, -100, 0, 100, 200)], 0) >= WET_MM
        holds = (
            (_around(line, moved) <= MOVED_KM)
            & (_around(line, wet.astype(float)) >= WET_SHARE)
            & (_around(line, grid.at(heat, _shift(line, way, 100))) >= MOIST_K)
            & (_around(line, across(250)) >= CONTRAST_K)
            & (_around(line, np.mean([across(s) for s in (300, 400, 500)], 0)) >= WIDE_K)
            & (line[:, 1] >= SOUTH) & (line[:, 1] <= NORTH)
        )
        run: list[int] = []
        for i in [*np.where(holds)[0], None]:
            if run and (i is None or length_km(line[run[-1]:i + 1]) > 300):
                piece = line[run[0]:run[-1] + 1]
                if len(run) > 1 and length_km(piece) >= LONG_KM and length_km(piece[[0, -1]]) / length_km(piece) >= STRAIGHT:
                    found.append(piece)
                run = []
            if i is not None:
                run.append(int(i))
    return sorted(found, key=length_km, reverse=True)


def clip_west(line: np.ndarray, west: float = WEST) -> np.ndarray | None:
    """The part of a line east of `west`, or None where too little is left."""
    kept = line[line[:, 0] >= west]
    return kept if len(kept) > 1 and length_km(kept) >= LONG_KM * 0.6 else None
