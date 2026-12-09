"""
Plot a server-stepped sweep live, one window at a time as it streams in.
Run from the radiohound-module folder:

    python3 live_sweep.py <fmin_mhz> <fmax_mhz>                 # default node
    python3 live_sweep.py 2400 2500 --mac 3484e4f58836
    python3 live_sweep.py 900 960 --repeat 0                    # sweep again until the window closes
    python3 live_sweep.py 900 960 --save sweep.png              # also save the last sweep

Close the plot window or press Ctrl-C to stop; that closes the stream, which
stops the sweep. Request frequencies are MHz; results are Hz.
"""
import argparse
import itertools

import matplotlib.pyplot as plt
import numpy as np

import radiohound as rh

DEFAULT_MAC = "40bd322117db"


def dbm(watts):
    return 10 * np.log10(np.maximum(watts, 1e-20)) + 30


def one_sweep(args, fig, ax, previous):
    """Stream one sweep onto ax. Returns its windows, or None if the plot was closed."""
    for line in previous:
        line.set_color("0.8")          # last sweep in grey, for comparison
    lines = []
    stream = rh.sweep(args.mac, fmin=args.fmin, fmax=args.fmax, gain=args.gain,
                      rbw=args.rbw, timeout=args.timeout, doBlock=False)
    try:
        for i, w in enumerate(stream):
            if not plt.fignum_exists(fig.number):
                return None             # window closed: leaving the loop closes the stream
            for line in previous:
                line.remove()
            previous = []
            lines += ax.plot(w.frequencies / 1e6, dbm(w.data), color="C0", lw=0.8)
            done = (w.frequencies[-1] / 1e6 - args.fmin) / (args.fmax - args.fmin)
            ax.set_title(f"Node {args.mac}: window {i + 1}, {min(done, 1):.0%} of "
                         f"{args.fmin:g}-{args.fmax:g} MHz")
            ax.relim()
            ax.autoscale_view(scalex=False)
            plt.pause(0.001)
    finally:
        stream.close()
    for line in previous:
        line.remove()
    status = "complete" if stream.complete else f"incomplete: {stream.error}"
    ax.set_title(f"Node {args.mac}: {len(stream.results)} windows, "
                 f"{args.fmin:g}-{args.fmax:g} MHz ({status})")
    print(f"{len(stream.results)} windows, {status}")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fmin", type=float, help="MHz")
    ap.add_argument("fmax", type=float, help="MHz")
    ap.add_argument("--mac", default=DEFAULT_MAC)
    ap.add_argument("--gain", type=int)
    ap.add_argument("--rbw", type=float, help="Hz")
    ap.add_argument("--timeout", type=int, default=15, help="seconds per window")
    ap.add_argument("--repeat", type=int, default=1, help="number of sweeps; 0 = until closed")
    ap.add_argument("--save", help="save the figure here after the last sweep")
    args = ap.parse_args()

    plt.ion()
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.set(xlim=(args.fmin, args.fmax), xlabel="Frequency (MHz)",
           ylabel="Power per bin (dBm)")
    ax.grid(alpha=0.3)
    fig.tight_layout()

    lines = []
    counter = itertools.count() if args.repeat == 0 else range(args.repeat)
    try:
        for _ in counter:
            lines = one_sweep(args, fig, ax, lines)
            if lines is None:
                return
    except KeyboardInterrupt:
        print("stopped")
    if args.save:
        fig.savefig(args.save, dpi=200)
        print("saved", args.save)
    if plt.fignum_exists(fig.number):
        plt.ioff()
        plt.show()


if __name__ == "__main__":
    main()
