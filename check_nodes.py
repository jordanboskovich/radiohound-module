"""
Live end-to-end check of the radiohound module against one node.
Run from the radiohound-module folder:

    python3 live_test.py                  # default node
    python3 live_test.py <mac>            # another node
    python3 live_test.py <mac> --plot     # also save report figures (needs matplotlib)
    python3 live_test.py <mac> --edge     # also sweep up to the node's top frequency

Every check runs even if an earlier one fails. Takes about a minute.
Request frequencies are MHz; results are Hz (radiohound_app 9542f75).
Exit code is 1 if any check fails.
"""
import argparse
import sys
import time
import warnings

import numpy as np
import requests

import radiohound as rh

DEFAULT_MAC = "40bd322117db"
UNKNOWN_MAC = "000000000000"
BAND_TIMEOUT = 30        # s, for span scans and node-stepped sweeps

checks = []              # (name, status, seconds, detail)
facts = {}               # numbers worth putting in the report
state = {}               # results later checks build on


# --- helpers -----------------------------------------------------------------

class Skip(Exception):
    pass


class Warn(Exception):
    pass


def run(name, fn):
    t = time.time()
    try:
        detail = fn() or ""
        status = "PASS"
    except Skip as e:
        status, detail = "SKIP", str(e)
    except Warn as e:
        status, detail = "WARN", str(e)
    except AssertionError as e:
        status, detail = "FAIL", str(e)
    except Exception as e:
        status, detail = "FAIL", f"{type(e).__name__}: {e}"
    dt = time.time() - t
    checks.append((name, status, dt, detail))
    print(f"{status:4}  {name:34} {dt:5.1f} s  {detail}", flush=True)


def need(*keys):
    missing = [k for k in keys if k not in state]
    if missing:
        raise Skip(f"needs {', '.join(missing)} from an earlier check")


def status_code(err):
    return getattr(getattr(err, "response", None), "status_code", None)


def expect_http(code, fn):
    try:
        fn()
    except requests.exceptions.HTTPError as e:
        assert status_code(e) == code, f"expected {code}, got {status_code(e)}: {e}"
        return f"{code} as expected"
    raise AssertionError(f"expected HTTP {code}, but the call succeeded")


def coverage(freqs, lo_mhz, hi_mhz):
    """Fraction of [lo, hi] MHz covered by a frequency axis in Hz."""
    lo, hi = lo_mhz * 1e6, hi_mhz * 1e6
    a, b = max(freqs[0], lo), min(freqs[-1], hi)
    return max(0.0, b - a) / (hi - lo)


def mhz(hz):
    return f"{hz / 1e6:.3f}"


def dbm(watts):
    return 10 * np.log10(np.maximum(watts, 1e-20)) + 30


# --- checks ------------------------------------------------------------------

def c_node():
    n = rh.get_node(MAC)
    online = rh.is_online(MAC)
    sensors = rh.nodestats(MAC)
    rx = next((s for s in sensors if s.get("type") == "sensors.rf.receiver"), None)
    assert rx, f"node reports no RF receiver (sensors: {sensors})"
    caps = rx.get("capabilities", {})
    state["fmin_cap"], state["fmax_cap"] = caps.get("frequency_min"), caps.get("frequency_max")
    facts["node"] = f"{n.get('short_name')} ({MAC}), {n.get('hardware_type')}"
    facts["software"] = f"{n.get('software_version')} on {n.get('git_branch')}"
    facts["range_MHz"] = f"{mhz(state['fmin_cap'])}-{mhz(state['fmax_cap'])}"
    detail = f"{n.get('short_name')}, sw {n.get('software_version')}, range {facts['range_MHz']} MHz"
    if not online:
        raise Warn("node reports offline; continuing anyway. " + detail)
    return detail


def c_guard():
    real_get = rh.requests.get
    rh.requests.get = lambda *a, **k: (_ for _ in ()).throw(AssertionError("guard made an HTTP call"))
    try:
        rh.scan(MAC, freq=915e6)
    except ValueError:
        return "Hz input rejected before any request"
    finally:
        rh.requests.get = real_get
    raise AssertionError("scan(freq=915e6) was not rejected")


def c_zero_span():
    lo, hi = state.get("fmin_cap"), state.get("fmax_cap")
    f0 = 915.0
    if lo is not None and hi is not None and not (lo + 30e6 < f0 * 1e6 < hi - 30e6):
        f0 = round((lo + hi) / 2 / 1e6)
    state["f0"] = f0
    t = time.time()
    r = rh.scan(MAC, freq=f0)
    facts["zero_span_round_trip_s"] = round(time.time() - t, 2)
    m, f = r.metadata, r.frequencies
    assert r.data.size == m["xcount"] == f.size, \
        f"{r.data.size} values, xcount {m['xcount']}, {f.size} frequencies"
    assert np.all(np.diff(f) > 0), "frequency axis is not increasing"
    assert m["xstart"] <= f0 * 1e6 <= m["xstop"], (
        f"axis {mhz(m['xstart'])}-{mhz(m['xstop'])} MHz doesn't contain {f0} MHz: "
        "the Icarus d63be18 offset bug? Don't trust this node's frequencies")
    width = m["xstop"] - m["xstart"]
    state.update(r0=r, width_mhz=width / 1e6, spacing=float(np.median(np.diff(f))))
    facts.update(zero_span_points=r.data.size, window_MHz=round(width / 1e6, 3),
                 xstart_xstop_MHz=f"{mhz(m['xstart'])}-{mhz(m['xstop'])}")
    offset = abs(r.center_frequency - f0 * 1e6)
    detail = (f"{r.data.size} pts over {width / 1e6:.2f} MHz "
              f"({mhz(m['xstart'])}-{mhz(m['xstop'])}), center off by {offset:g} Hz")
    if offset > 0.25:
        raise Warn(detail + " (expected 0 with the new API)")
    if not np.all(np.isfinite(r.data)) or np.any(r.data <= 0):
        raise Warn(detail + "; some values are non-finite or <= 0")
    return detail


def c_rbw():
    need("r0")
    r = rh.scan(MAC, freq=state["f0"], rbw=46875)
    ratio = r.data.size / state["r0"].data.size
    spacing = float(np.median(np.diff(r.frequencies)))
    detail = (f"{r.data.size} pts vs {state['r0'].data.size} at default; "
              f"bin spacing {spacing:.1f} Hz (default {state['spacing']:.1f})")
    assert 0.4 < ratio < 0.6, detail + ": expected about half the points"
    if abs(spacing / 46875 - 1) > 0.05:
        raise Warn(detail + ": spacing doesn't match rbw (RTL-SDR axis question?)")
    return detail


def c_batch():
    need("f0")
    r = rh.scan(MAC, freq=state["f0"], batch=7)
    assert r.batch == 7, f"batch came back as {r.batch!r}"
    return "batch=7 echoed back"


def band_around_f0(windows):
    span = round(windows * state["width_mhz"], 3)
    return state["f0"] - span / 2, state["f0"] + span / 2, span


def c_span():
    need("width_mhz")
    lo, hi, span = band_around_f0(1.5)
    t = time.time()
    r = rh.scan(MAC, freq=state["f0"], span=span, timeout=BAND_TIMEOUT)
    dt = time.time() - t
    cov = coverage(r.frequencies, lo, hi)
    state["r_span"] = r
    facts["span_scan"] = f"{span} MHz -> {r.data.size} pts in {dt:.1f} s"
    detail = (f"{span} MHz span: {r.data.size} pts, axis {mhz(r.frequencies[0])}-"
              f"{mhz(r.frequencies[-1])} MHz, covers {cov:.0%} of the band")
    assert cov > 0.5, detail
    if cov < 0.95:
        raise Warn(detail)
    return detail


def c_fmin_fmax():
    need("r_span")
    lo, hi, _ = band_around_f0(1.5)
    r = rh.scan(MAC, fmin=lo, fmax=hi, timeout=BAND_TIMEOUT)
    n_span = state["r_span"].data.size
    detail = f"{r.data.size} pts (freq+span gave {n_span})"
    assert coverage(r.frequencies, lo, hi) > 0.5, detail + "; doesn't cover the band"
    if abs(r.data.size - n_span) > 1:
        raise Warn(detail + "; same band should give the same count")
    return detail


def c_raw(calibrated):
    def fn():
        need("f0")
        c = rh.raw(MAC, freq=state["f0"], n_samples=65536, calibrated=calibrated)
        assert c.samples.size > 0, "no samples"
        assert c.times.size == c.samples.size, "times and samples differ in length"
        off = abs(c.center_frequency - state["f0"] * 1e6)
        detail = (f"{c.samples.size} samples, {c.samples.dtype}, "
                  f"{c.sample_rate / 1e6:g} MS/s, range [{c.samples.min():.3g}, "
                  f"{c.samples.max():.3g}], center off by {off:g} Hz")
        if not calibrated:
            facts["raw"] = detail
        if c.samples.size != 65536:
            raise Warn(detail + " (asked for 65536)")
        if off > 1:
            raise Warn(detail)
        return detail
    return fn


def sweep_band():
    lo = state["f0"]
    return lo, round(lo + 2.5 * state["width_mhz"], 3)


def c_sweep_block():
    need("width_mhz")
    lo, hi = sweep_band()
    t = time.time()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        s = rh.sweep(MAC, fmin=lo, fmax=hi, timeout=15)
    dt = time.time() - t
    assert len(s) > 0, f"no windows; error: {s.error}"
    f, p = rh.join_windows(s)
    state.update(sweep=s, joined=(f, p))
    gaps = [w2.frequencies[0] - w1.frequencies[-1] for w1, w2 in zip(s, s[1:])]
    worst = max(gaps, key=abs) if gaps else 0
    cov = coverage(f, lo, hi)
    facts["server_sweep"] = (f"{lo}-{hi} MHz -> {len(s)} windows, {f.size} joined pts, "
                             f"{dt:.1f} s, complete={s.complete}")
    detail = (f"{len(s)} windows in {dt:.1f} s, complete={s.complete}, "
              f"covers {cov:.0%}, largest seam {worst:+.0f} Hz")
    assert s.complete, detail + f"; error: {s.error}"
    assert len(s) == s.segments, detail + f"; server reported {s.segments} segments"
    assert np.all(np.diff(f) > 0), detail + "; joined axis not increasing (overlapping windows?)"
    if caught:
        raise Warn(detail + "; warning: " + str(caught[0].message))
    if cov < 0.95 or abs(worst) > 2 * state["spacing"]:
        raise Warn(detail)
    return detail


def c_sweep_stream():
    need("width_mhz")
    lo, hi = sweep_band()
    t = time.time()
    stream = rh.sweep(MAC, fmin=lo, fmax=hi, doBlock=False, timeout=15)
    first = None
    for w in stream:
        first = time.time() - t
        break
    assert first is not None, f"no window arrived; error: {stream.error}"
    assert len(stream.results) == 1 and stream.complete is None, "break didn't stop iteration"
    t2 = time.time()
    rh.scan(MAC, freq=state["f0"])
    facts["time_to_first_window_s"] = round(first, 2)
    return (f"first window after {first:.1f} s; stopped early; "
            f"node answered a scan {time.time() - t2:.1f} s later")


def c_sweep_node():
    need("joined")
    lo, hi = sweep_band()
    t = time.time()
    r = rh.sweep(MAC, fmin=lo, fmax=hi, stepping="node", timeout=BAND_TIMEOUT)
    dt = time.time() - t
    assert isinstance(r, rh.ScanResult), f"got {type(r).__name__}"
    fj, pj = state["joined"]
    cov = coverage(r.frequencies, lo, hi)
    a, b = max(fj[0], r.frequencies[0]), min(fj[-1], r.frequencies[-1])
    level = "no overlap to compare"
    if b > a:
        grid = np.linspace(a, b, 500)
        diff = np.interp(grid, r.frequencies, dbm(r.data)) - np.interp(grid, fj, dbm(pj))
        level = f"median level difference {np.median(diff):+.1f} dB"
    state["node_sweep"] = r
    facts["node_sweep"] = f"{lo}-{hi} MHz -> {r.data.size} pts in {dt:.1f} s"
    detail = (f"{r.data.size} pts in {dt:.1f} s (joined server sweep: {fj.size}); "
              f"covers {cov:.0%}; {level}")
    if cov < 0.95:
        raise Warn(detail)
    return detail


def c_404():
    need("f0")
    return expect_http(404, lambda: rh.scan(UNKNOWN_MAC, freq=state["f0"]))


def c_422_shape():
    need("f0")
    return expect_http(422, lambda: rh.scan(MAC, fmin=state["f0"]))


def c_422_sweep():
    need("f0")
    return expect_http(422, lambda: rh.sweep(MAC, freq=state["f0"]))


def c_422_stepping():
    need("width_mhz")
    lo, hi = sweep_band()
    return expect_http(422, lambda: rh.sweep(MAC, fmin=lo, fmax=hi, stepping="bogus"))


def c_edge():
    need("width_mhz", "fmax_cap")
    hi = round(state["fmax_cap"] / 1e6, 3)
    lo = round(hi - 1.5 * state["width_mhz"], 3)
    try:
        s = rh.sweep(MAC, fmin=lo, fmax=hi, strict=True, timeout=15)
    except rh.SweepIncomplete as e:
        raise Warn(f"{lo}-{hi} MHz stopped after {len(e.results)} windows: {e.error} "
                   "(the known last-window-past-max edge case)")
    return f"{lo}-{hi} MHz: {len(s)} windows, complete"


def save_plots():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    saved = []
    if "r0" in state:
        r = state["r0"]
        fig, ax = plt.subplots(figsize=(8, 3.5))
        ax.plot(r.frequencies / 1e6, dbm(r.data), lw=0.8)
        ax.set(xlabel="Frequency (MHz)", ylabel="Power per bin (dBm)",
               title=f"Zero-span scan at {state['f0']:g} MHz, node {MAC}")
        fig.tight_layout(); name = f"live_{MAC}_zero_span.png"; fig.savefig(name, dpi=200)
        saved.append(name)
    if "joined" in state:
        fig, ax = plt.subplots(figsize=(8, 3.5))
        f, p = state["joined"]
        ax.plot(f / 1e6, dbm(p), lw=0.8, label=f"server-stepped, {len(state['sweep'])} windows joined")
        if "node_sweep" in state:
            r = state["node_sweep"]
            ax.plot(r.frequencies / 1e6, dbm(r.data), lw=0.8, alpha=0.7, label="node-stepped")
        ax.set(xlabel="Frequency (MHz)", ylabel="Power per bin (dBm)",
               title=f"Sweep {sweep_band()[0]:g}-{sweep_band()[1]:g} MHz, node {MAC}")
        ax.legend(); fig.tight_layout(); name = f"live_{MAC}_sweep.png"; fig.savefig(name, dpi=200)
        saved.append(name)
    return saved


# --- main --------------------------------------------------------------------

def main():
    global MAC
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mac", nargs="?", default=DEFAULT_MAC)
    ap.add_argument("--plot", action="store_true", help="save figures for the report")
    ap.add_argument("--edge", action="store_true", help="also sweep up to the node's top frequency")
    args = ap.parse_args()
    MAC = args.mac

    print(f"radiohound live test: node {MAC}, API {rh.BASE_URL}\n")
    run("node status (get_node/is_online)", c_node)
    run("MHz guard rejects Hz input", c_guard)
    run("scan: zero-span", c_zero_span)
    run("scan: rbw changes point count", c_rbw)
    run("scan: batch echoed", c_batch)
    run("scan: freq + span", c_span)
    run("scan: fmin + fmax", c_fmin_fmax)
    run("raw: uncalibrated", c_raw(False))
    run("raw: calibrated", c_raw(True))
    run("sweep: server-stepped, blocking", c_sweep_block)
    run("sweep: streamed, break early", c_sweep_stream)
    run("sweep: node-stepped", c_sweep_node)
    run("error: unknown node -> 404", c_404)
    run("error: bad request shape -> 422", c_422_shape)
    run("error: sweep with no band -> 422", c_422_sweep)
    run("error: bad stepping -> 422", c_422_stepping)
    if args.edge:
        run("sweep: up to node's max (strict)", c_edge)

    counts = {s: sum(1 for c in checks if c[1] == s) for s in ("PASS", "WARN", "FAIL", "SKIP")}
    print("\n" + ", ".join(f"{v} {k.lower()}" for k, v in counts.items() if v))
    print("\nNumbers for the report:")
    for k, v in facts.items():
        print(f"  {k:24} {v}")
    if args.plot:
        try:
            print("\nSaved: " + ", ".join(save_plots()))
        except ImportError:
            print("\n--plot needs matplotlib")
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())