"""
Offline tests for radiohound.py: requests.get is replaced by a fake, so nothing
is sent to a server. Run with `python3 test_radiohound.py` (or pytest).
"""

import base64
import gc
import json
import warnings

import numpy
import requests

import radiohound

MAC = "3484e4f58836"


class FakeResponse:
    def __init__(self, body=None, status=200, lines=None, url="http://fake"):
        self.body = body
        self.status_code = status
        self.lines = lines or []
        self.url = url
        self.text = json.dumps(body) if body is not None else ""
        self.closed = False

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        if self.body is None:
            raise ValueError("no JSON")
        return self.body

    def iter_lines(self):
        for line in self.lines:
            if isinstance(line, Exception):
                raise line
            yield line.encode()

    def close(self):
        self.closed = True


class FakeGet:
    """Stands in for requests.get; records each call, returns `response`."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, url, params=None, **kwargs):
        self.calls.append({"url": url, "params": params, **kwargs})
        return self.response

    def __enter__(self):
        self._real = radiohound.requests.get
        radiohound.requests.get = self
        return self

    def __exit__(self, *exc):
        radiohound.requests.get = self._real


def _b64(array):
    return base64.b64encode(array.tobytes()).decode()


def periodogram(fmin, fmax, n=5, batch=0):
    data = numpy.arange(1, n + 1, dtype="float32") * 1e-12
    return {
        "data": _b64(data), "type": "float32", "mac_address": MAC,
        "timestamp": "2026-11-17T12:00:00.000000+00:00",
        "center_frequency": (fmin + fmax) / 2, "sample_rate": 48e6,
        "batch": batch,
        "metadata": {"data_type": "periodogram", "fmin": fmin, "fmax": fmax,
                     "xstart": fmin, "xstop": fmax, "xcount": n, "gps_lock": True},
        "requested": {"fmin": fmin, "fmax": fmax},
    }


def raw_payload(n=8):
    samples = numpy.linspace(-1, 1, n).astype("float32")
    return {
        "data": _b64(samples), "type": "float32", "mac_address": MAC,
        "timestamp": "2026-11-17T12:00:00.000000+00:00",
        "center_frequency": 915e6, "sample_rate": 48e6, "gain": 3, "batch": 7,
        "metadata": {"data_type": "raw", "sample_count": n,
                     "capture_duration_s": n / 48e6, "real_sampling": True,
                     "calibrated": False, "gps_lock": False, "scan_time": 0.1},
        "requested": {"center_frequency": 915e6, "gain": 3, "N_samples": n,
                      "calibrated": False},
    }


def ndjson(*messages):
    return [json.dumps(m) for m in messages]


def segment(i, fmin, fmax):
    return {"type": "segment", "index": i, "result": periodogram(fmin, fmax)}


def end(complete, segments, error=None):
    return {"type": "end", "complete": complete, "segments": segments, "error": error}


# --- params sent -----------------------------------------------------------

def test_scan_sends_mhz_and_omits_none():
    with FakeGet(FakeResponse(periodogram(903e6, 927e6))) as get:
        radiohound.scan(MAC, freq=915)
    call = get.calls[0]
    assert call["url"] == f"{radiohound.BASE_URL}/scan/{MAC}"
    assert call["params"] == {"freq": 915, "timeout": 10}
    assert call["timeout"] == 10 + radiohound.SERVER_GRACE + radiohound.HTTP_MARGIN


def test_scan_band_params():
    with FakeGet(FakeResponse(periodogram(902e6, 928e6))) as get:
        radiohound.scan(MAC, fmin=902, fmax=928, gain=3, rbw=11718.75,
                   batch=2, timeout=20)
    assert get.calls[0]["params"] == {"fmin": 902, "fmax": 928, "gain": 3,
                                      "rbw": 11718.75, "batch": 2, "timeout": 20}
    assert get.calls[0]["timeout"] == 25


def test_raw_params():
    with FakeGet(FakeResponse(raw_payload())) as get:
        radiohound.raw(MAC, freq=915, n_samples=8, calibrated=True)
    call = get.calls[0]
    assert call["url"] == f"{radiohound.BASE_URL}/scan/{MAC}/raw"
    assert call["params"] == {"freq": 915, "n_samples": 8,
                              "calibrated": "true", "timeout": 10}


def test_sweep_node_stepping():
    with FakeGet(FakeResponse(periodogram(4.4e9, 4.448e9))) as get:
        r = radiohound.sweep(MAC, fmin=4400, fmax=4448, stepping="node",
                             timeout=20)
    call = get.calls[0]
    assert call["url"] == f"{radiohound.BASE_URL}/scan/{MAC}/sweep"
    assert call["params"] == {"fmin": 4400, "fmax": 4448, "timeout": 20,
                              "stepping": "node"}
    assert call["timeout"] == 25
    assert "stream" not in call          # plain request, not a streamed read
    assert isinstance(r, radiohound.ScanResult)


def test_node_stepping_ignores_strict_and_doblock():
    with FakeGet(FakeResponse(periodogram(4.4e9, 4.448e9))):
        r = radiohound.sweep(MAC, fmin=4400, fmax=4448, stepping="node",
                             strict=True, doBlock=False)
    assert isinstance(r, radiohound.ScanResult)


def test_node_stepping_failure_raises_http_error():
    for strict in (False, True):
        resp = FakeResponse({"detail": "Node did not respond in time"}, status=504)
        with FakeGet(resp):
            try:
                radiohound.sweep(MAC, fmin=4400, fmax=4448,
                                 stepping="node", strict=strict)
            except requests.exceptions.HTTPError as exc:
                assert "504" in str(exc)
            else:
                raise AssertionError("no HTTPError")


# --- decoding --------------------------------------------------------------

def test_scan_result_decoding():
    with FakeGet(FakeResponse(periodogram(100e6, 104e6, batch=4))):
        r = radiohound.scan(MAC, freq=102)
    assert numpy.allclose(r.data, numpy.arange(1, 6) * 1e-12)
    assert numpy.allclose(r.frequencies, [100e6, 101e6, 102e6, 103e6, 104e6])
    assert r.batch == 4 and r.gps_lock is True


def test_raw_result_decoding():
    with FakeGet(FakeResponse(raw_payload(n=8))):
        cap = radiohound.raw(MAC, freq=915)
    assert numpy.allclose(cap.samples, numpy.linspace(-1, 1, 8))
    assert numpy.allclose(cap.times, numpy.arange(8) / 48e6)
    assert cap.batch == 7 and cap.gain == 3 and cap.gps_lock is False
    assert cap.metadata["data_type"] == "raw"
    assert "RawResult" in repr(cap)


# --- errors ----------------------------------------------------------------

def test_api_error_carries_detail():
    with FakeGet(FakeResponse({"detail": "Node not found"}, status=404)):
        try:
            radiohound.scan("nope", freq=915)
        except requests.exceptions.HTTPError as exc:
            assert "404" in str(exc) and "Node not found" in str(exc)
        else:
            raise AssertionError("no HTTPError")


def test_streamed_sweep_http_error():
    detail = [{"loc": ["query", "fmin"], "msg": "bad"}]
    resp = FakeResponse({"detail": detail}, status=422)
    with FakeGet(resp):
        try:
            radiohound.sweep(MAC, fmin=1, fmax=2)
        except requests.exceptions.HTTPError as exc:
            assert "422" in str(exc) and "bad" in str(exc)
        else:
            raise AssertionError("no HTTPError")
    assert resp.closed


# --- streamed sweeps -------------------------------------------------------

def test_complete_sweep():
    lines = ndjson(segment(0, 4.400e9, 4.424e9), segment(1, 4.424e9, 4.448e9),
                   end(True, 2))
    with FakeGet(FakeResponse(lines=lines)) as get:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = radiohound.sweep(MAC, fmin=4400, fmax=4448)
    call = get.calls[0]
    assert call["params"]["stepping"] == "server"
    assert call["stream"] is True
    assert call["timeout"] == (radiohound.CONNECT_TIMEOUT, 15)
    assert isinstance(result, radiohound.SweepResult) and len(result) == 2
    assert all(isinstance(r, radiohound.ScanResult) for r in result)
    assert result.complete is True and result.error is None and result.segments == 2
    assert get.response.closed


def test_incomplete_sweep_warns():
    lines = ndjson(segment(0, 4.400e9, 4.424e9), end(False, 1, "Node did not respond"))
    with FakeGet(FakeResponse(lines=lines)):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = radiohound.sweep(MAC, fmin=4400, fmax=4448)
    assert len(caught) == 1 and "Node did not respond" in str(caught[0].message)
    assert len(result) == 1 and result.complete is False
    assert result.error == "Node did not respond"


def test_incomplete_sweep_strict_raises():
    lines = ndjson(segment(0, 4.400e9, 4.424e9), end(False, 1, "Node did not respond"))
    with FakeGet(FakeResponse(lines=lines)):
        try:
            radiohound.sweep(MAC, fmin=4400, fmax=4448, strict=True)
        except radiohound.SweepIncomplete as exc:
            assert len(exc.results) == 1
            assert isinstance(exc.results[0], radiohound.ScanResult)
            assert exc.error == "Node did not respond"
        else:
            raise AssertionError("no SweepIncomplete")


def test_stream_without_end_line():
    lines = ndjson(segment(0, 4.400e9, 4.424e9))
    with FakeGet(FakeResponse(lines=lines)):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = radiohound.sweep(MAC, fmin=4400, fmax=4448)
    assert len(caught) == 1
    assert result.complete is False and len(result) == 1
    assert "end line" in result.error


def test_connection_dropped_mid_stream():
    lines = ndjson(segment(0, 4.400e9, 4.424e9))
    lines.append(requests.exceptions.ChunkedEncodingError("reset"))
    with FakeGet(FakeResponse(lines=lines)):
        try:
            radiohound.sweep(MAC, fmin=4400, fmax=4448, strict=True)
        except radiohound.SweepIncomplete as exc:
            assert len(exc.results) == 1 and "connection lost" in exc.error
        else:
            raise AssertionError("no SweepIncomplete")


def test_sweep_stream_yields_live():
    lines = ndjson(segment(0, 4.400e9, 4.424e9), segment(1, 4.424e9, 4.448e9),
                   end(True, 2))
    with FakeGet(FakeResponse(lines=lines)):
        stream = radiohound.sweep(MAC, fmin=4400, fmax=4448, doBlock=False)
        assert isinstance(stream, radiohound.SweepStream) and stream.complete is None
        seen = [w for w in stream]
    assert len(seen) == 2 and stream.results == seen
    assert stream.complete is True and stream.segments == 2


def _two_windows():
    return FakeResponse(lines=ndjson(segment(0, 4.400e9, 4.424e9),
                                     segment(1, 4.424e9, 4.448e9), end(True, 2)))


def test_sweep_stream_break_closes_connection():
    resp = _two_windows()
    gc.disable()   # break alone must close it, without the cyclic collector
    try:
        with FakeGet(resp), warnings.catch_warnings():
            warnings.simplefilter("error")
            for w in radiohound.sweep(MAC, fmin=4400, fmax=4448, doBlock=False):
                break
        assert resp.closed
    finally:
        gc.enable()


def test_sweep_stream_break_closes_named_stream():
    resp = _two_windows()
    gc.disable()
    try:
        with FakeGet(resp), warnings.catch_warnings():
            warnings.simplefilter("error")
            stream = radiohound.sweep(MAC, fmin=4400, fmax=4448, doBlock=False)
            for w in stream:
                break
        assert resp.closed
        assert len(stream.results) == 1 and stream.complete is None
    finally:
        gc.enable()


def test_sweep_stream_iterates_once():
    with FakeGet(_two_windows()):
        stream = radiohound.sweep(MAC, fmin=4400, fmax=4448, doBlock=False)
        assert len(list(stream)) == 2
    try:
        iter(stream)
    except RuntimeError as exc:
        assert "once" in str(exc)
    else:
        raise AssertionError("no RuntimeError")
    assert len(stream.results) == 2 and stream.complete is True


def test_sweep_stream_close_without_iterating():
    resp = _two_windows()
    with FakeGet(resp):
        stream = radiohound.sweep(MAC, fmin=4400, fmax=4448, doBlock=False)
    assert not resp.closed
    stream.close()
    assert resp.closed


def test_cut_off_line_keeps_windows():
    lines = ndjson(segment(0, 4.400e9, 4.424e9)) + ['{"type": "segm']
    with FakeGet(FakeResponse(lines=lines)) as get:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = radiohound.sweep(MAC, fmin=4400, fmax=4448)
    assert len(caught) == 1 and get.response.closed
    assert len(result) == 1 and result.complete is False and result.segments == 1
    assert "unreadable line" in result.error


def test_cut_off_line_strict_raises():
    lines = ndjson(segment(0, 4.400e9, 4.424e9)) + ['{"type": "segm']
    with FakeGet(FakeResponse(lines=lines)):
        try:
            radiohound.sweep(MAC, fmin=4400, fmax=4448, strict=True)
        except radiohound.SweepIncomplete as exc:
            assert len(exc.results) == 1 and "unreadable line" in exc.error
        else:
            raise AssertionError("no SweepIncomplete")


# --- node status -----------------------------------------------------------

def test_nodestats_returns_sensors():
    sensors = [{"type": "sensors.rf.receiver", "capabilities": {"gain_range": [-10, 35, 3]}}]
    with FakeGet(FakeResponse({"active": True, "sensors": sensors})) as get:
        assert radiohound.nodestats(MAC) == sensors
    assert get.calls[0]["url"] == f"{radiohound.BASE_URL}/node/{MAC}"


# --- join_windows ----------------------------------------------------------

def test_join_windows_drops_shared_edge():
    a = radiohound.ScanResult(periodogram(100e6, 104e6))
    b = radiohound.ScanResult(periodogram(104e6, 108e6))
    freqs, power = radiohound.join_windows([a, b])
    assert freqs.size == power.size == 9
    assert numpy.allclose(freqs, numpy.linspace(100e6, 108e6, 9))
    assert numpy.allclose(power, numpy.concatenate([a.data, b.data[1:]]))


def test_join_windows_keeps_gap():
    a = radiohound.ScanResult(periodogram(100e6, 104e6))
    b = radiohound.ScanResult(periodogram(105e6, 109e6))
    freqs, _ = radiohound.join_windows([a, b])
    assert freqs.size == 10


# --- MHz guard -------------------------------------------------------------

def test_guard_rejects_hz_without_http_call():
    calls = [lambda: radiohound.scan(MAC, freq=915e6),
             lambda: radiohound.scan(MAC, fmin=902, fmax=928e6),
             lambda: radiohound.raw(MAC, freq=915e6),
             lambda: radiohound.sweep(MAC, freq=915, span=26e6),
             lambda: radiohound.sweep(MAC, fmin=4.4e9, fmax=4.448e9, stepping="node")]
    for call in calls:
        with FakeGet(FakeResponse(periodogram(903e6, 927e6))) as get:
            try:
                call()
            except ValueError as exc:
                assert "MHz" in str(exc)
            else:
                raise AssertionError("no ValueError")
        assert get.calls == []


def test_fractional_mhz_sent_as_given():
    with FakeGet(FakeResponse(periodogram(433.8e6, 434.04e6))) as get:
        radiohound.scan(MAC, freq=433.92)
    assert get.calls[0]["params"]["freq"] == 433.92


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as exc:
            failed += 1
            print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
