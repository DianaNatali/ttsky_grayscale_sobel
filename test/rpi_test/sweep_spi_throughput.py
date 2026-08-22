"""
Sweep SPI frequencies at a fixed ASIC clock and log throughput + correctness,
then bisect the boundary between the last clean frequency and the first
failing one.

Builds on test_process_image.py: reuses its input preparation, software
reference models and output reshaping, so there is a single source of truth
for the pixel stream format and the Sobel streaming emulation.

The ASIC clock is NOT set from here. Set it on the commander first:
    tt.mode = RPMode.SAFE
    tt.clock_project_PWM(50000000)
then run this script with the matching --asic-freq.

Sweep strategy:
    1. Coarse pass over the scaled sweep points, climbing in frequency.
    2. On the first mismatch, stop climbing and bisect between the last clean
       frequency and the failing one until the bracket is narrower than
       --refine-resolution, or until spidev quantisation makes further
       subdivision meaningless.

CSV columns (matches the plotting script):
    ASIC_Frequency_MHz, Process, SPI_Frequency_Hz,
    Throughput_PixelsPerSec, Difference_Score

Usage:
    python3 sweep_spi_throughput.py --asic-freq 50 --process 3
    python3 sweep_spi_throughput.py --asic-freq 50 --process 1 --refine-resolution 20000
    python3 sweep_spi_throughput.py --asic-freq 125 --process 2 --csv run2.csv
"""

import argparse
import csv
import os
import time

import cv2
import numpy as np
from matplotlib import pyplot as plt

import test_process_image as tpi
from test_gray_sobel import SpiBus, ImgPreprocessingASIC

GRAYSOBEL, SOBEL, GRAY, BYPASS = 0, 1, 2, 3

# Base sweep points, defined at 10 MHz ASIC clock and scaled linearly.
# The SPI limit scales as ~clk/10, governed by the rxtx_done synchroniser.
BASE_ASIC_MHZ = 10
BASE_SPI_FREQS = [200_000, 1_000_000, 2_000_000, 3_000_000,
                  3_800_000, 4_000_000, 5_000_000, 6_000_000]


# ----------------------------------------------------------------------
# Sweep list
# ----------------------------------------------------------------------
def scaled_spi_frequencies(asic_freq_mhz, steps_per_interval=5):
    """Scale the base sweep points to the current ASIC clock and interpolate."""
    scale = asic_freq_mhz / BASE_ASIC_MHZ
    anchors = [int(f * scale) for f in BASE_SPI_FREQS]

    freqs = []
    for i in range(len(anchors) - 1):
        f0, f1 = anchors[i], anchors[i + 1]
        step = (f1 - f0) / steps_per_interval
        freqs.extend(int(f0 + step * j) for j in range(steps_per_interval))
    freqs.append(anchors[-1])

    seen, unique = set(), []
    for f in freqs:
        if f not in seen:
            unique.append(f)
            seen.add(f)
    return unique


def actual_spi_freq(bus, requested):
    """
    Read back the frequency the SPI driver actually programmed.

    spidev quantises to core_clk / (2n), so several requested values collapse
    onto the same real clock. This matters twice: duplicate points would land
    on top of each other in the plot, and bisection would loop forever
    subdividing an interval the divider cannot resolve.
    """
    for attr in ("spi", "_spi", "device"):
        dev = getattr(bus, attr, None)
        if dev is not None and hasattr(dev, "max_speed_hz"):
            try:
                return int(dev.max_speed_hz)
            except (OSError, ValueError):
                pass
    return requested


# ----------------------------------------------------------------------
# Reference models (computed once, reused for every SPI frequency)
# ----------------------------------------------------------------------
def build_reference(process, prep):
    """Return the flattened reference pixel array for this process."""
    if process == BYPASS:
        return np.array([int(p, 2) for p in prep.array_input_image], dtype=np.int64)
    if process == GRAY:
        return tpi.sw_gray_reference().flatten().astype(np.int64)
    # GRAYSOBEL and SOBEL share the same reference: the SW model greyscales
    # internally, so both end at the same Sobel result.
    return tpi.sw_sobel_reference().flatten().astype(np.int64)


def difference_score(output, reference):
    """Number of pixels that differ from the reference."""
    if not output:
        return int(reference.size)
    hw = np.array(output, dtype=np.int64)
    n = min(hw.size, reference.size)
    mismatch = int(np.count_nonzero(hw[:n] != reference[:n]))
    # A short transfer counts the missing tail as wrong.
    return mismatch + abs(int(hw.size) - int(reference.size))


# ----------------------------------------------------------------------
# CSV housekeeping
# ----------------------------------------------------------------------
HEADER = ["ASIC_Frequency_MHz", "Process", "SPI_Frequency_Hz",
          "Throughput_PixelsPerSec", "Difference_Score"]


def sort_csv(path, dedupe=False):
    """
    Rewrite the CSV sorted by Process, then ASIC frequency, then SPI frequency.

    Runs append, and a sweep is interrupted and resumed often enough that the
    file ends up interleaved. Sorting in place keeps it readable and makes the
    plotting script's "last clean point" selection independent of write order.

    Repeated header lines from earlier appends are collapsed into one.
    With dedupe, a later measurement of the same (process, asic, spi) triplet
    replaces the earlier one.
    """
    if not os.path.exists(path):
        return

    with open(path, "r", newline="") as fh:
        rows = [r for r in csv.reader(fh) if r and r[0] != HEADER[0]]

    def key(row):
        try:
            return (float(row[1]), float(row[0]), float(row[2]))
        except (ValueError, IndexError):
            # Malformed lines sort last instead of crashing the run.
            return (float("inf"), float("inf"), float("inf"))

    if dedupe:
        unique = {}
        for row in rows:
            try:
                unique[(row[1], row[0], row[2])] = row
            except IndexError:
                continue
        rows = list(unique.values())

    rows.sort(key=key)

    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(HEADER)
        writer.writerows(rows)
    os.replace(tmp, path)  # atomic: a crash mid-write cannot truncate the data

    print(f"Sorted {len(rows)} rows in {path} "
          f"(process, ASIC freq, SPI freq){' with dedupe' if dedupe else ''}")


def probe_grid(f_start, f_stop, points=400):
    """
    List the SPI frequencies the driver can actually produce in a range.

    The BCM SPI clock is the core clock divided by an integer, so the
    achievable set is discrete and gets coarser as frequency rises. Bisecting
    below that spacing is meaningless: this shows the floor before you spend
    runs finding it.
    """
    print(f"Probing the achievable SPI grid between {f_start/1e6:.3f} and "
          f"{f_stop/1e6:.3f} MHz\n")

    grid = []
    step = max(1, int((f_stop - f_start) / points))
    for requested in range(int(f_start), int(f_stop) + 1, step):
        try:
            bus = SpiBus(requested)
        except OSError as e:
            print(f"  cannot open SPI at {requested}: {e}")
            break
        real = actual_spi_freq(bus, requested)
        for attr in ("close", "cleanup"):
            fn = getattr(bus, attr, None)
            if callable(fn):
                try:
                    fn()
                except OSError:
                    pass
                break
        if not grid or real != grid[-1]:
            grid.append(real)

    if not grid:
        print("  no frequencies read back - SpiBus does not expose the spidev "
              "handle, so the real clock cannot be verified")
        return

    print(f"  {len(grid)} distinct frequencies:\n")
    prev = None
    for f in grid:
        gap = "" if prev is None else f"   (+{(f - prev)/1e3:8.1f} kHz)"
        print(f"    {f/1e6:9.4f} MHz{gap}")
        prev = f
    print("\n  Set --refine-resolution no finer than the smallest gap near "
          "the region of interest.")


# ----------------------------------------------------------------------
# Figures
# ----------------------------------------------------------------------
# Note: your message spelled this "sweep_througput". Using the corrected
# spelling; change the constant if you want the literal folder name.
FIGURE_DIR = os.path.join(tpi.OUTPUT_DIR, "sweep_throughput")


def expected_shape(process):
    """Shape of the reshaped output for each process."""
    if process == BYPASS:
        return (240, 320, 3)
    if process == GRAY:
        return (240, 320)
    return (238, 318)


def render_image(process, output):
    """
    Reshape a raw output list into an image, tolerating short transfers.

    A failing or aborted run returns fewer pixels than the frame needs, and a
    plain reshape would raise instead of showing what actually came back.
    Missing pixels are padded with zeros so the truncation is visible as a
    black tail rather than hiding the failure behind an exception.
    """
    shape = expected_shape(process)

    if process == BYPASS:
        n_px = shape[0] * shape[1]
        vals = list(output[:n_px]) + [0] * max(0, n_px - len(output))
        rows = [[v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF] for v in vals]  # BGR
        return np.array(rows, dtype=np.uint8).reshape(shape)

    n_px = shape[0] * shape[1]
    vals = list(output[:n_px]) + [0] * max(0, n_px - len(output))
    return np.array(vals, dtype=np.uint8).reshape(shape)


def frame_tag(process, asic_mhz, spi_hz):
    """Filename stem carrying process, ASIC clock and SPI clock."""
    name = tpi.PROC_NAME[process].replace("+", "_")
    return f"{name}_asic{asic_mhz:g}MHz_spi{spi_hz/1e6:.3f}MHz"


def save_frames(sweeper, args):
    """
    Write the frame captured at the highest clean SPI frequency and at the
    lowest failing one, then display them.
    """
    if sweeper.clean_frame is None and sweeper.fail_frame is None:
        print("\nNo frames captured, nothing to plot.")
        return

    os.makedirs(FIGURE_DIR, exist_ok=True)
    process = args.process
    panels = []

    for frame, status in ((sweeper.clean_frame, "clean"),
                          (sweeper.fail_frame, "mismatch")):
        if frame is None:
            continue
        real_freq, output = frame
        img = render_image(process, output)
        stem = frame_tag(process, args.asic_freq, real_freq)
        path = os.path.join(FIGURE_DIR, f"{stem}_{status}.png")
        cv2.imwrite(path, img)
        print(f"  saved {path}")
        disp = cv2.cvtColor(img, cv2.COLOR_BGR2RGB) if process == BYPASS else img
        panels.append((f"{status}  {real_freq/1e6:.3f} MHz", disp))

    if args.no_show:
        return

    n = len(panels)
    fig, axes = plt.subplots(1, n, figsize=(5 * n, 4.5))
    if n == 1:
        axes = [axes]

    for ax, (title, img) in zip(axes, panels):
        ax.imshow(img, cmap=None if process == BYPASS else "gray",
                  vmin=None if process == BYPASS else 0,
                  vmax=None if process == BYPASS else 255)
        ax.set_title(title, fontsize=12)
        ax.axis("off")

    name = tpi.PROC_NAME[process].replace("+", "_")
    fig.suptitle(f"{name}  |  ASIC {args.asic_freq:g} MHz", fontsize=14)
    fig.tight_layout()
    plt.show()


# ----------------------------------------------------------------------
# Sweeper
# ----------------------------------------------------------------------
class Sweeper:
    def __init__(self, args, prep, reference, writer, fh):
        self.args = args
        self.prep = prep
        self.reference = reference
        self.writer = writer
        self.fh = fh
        self.logged = {}        # real_freq -> (throughput, diff)
        self.best_clean = None  # (real_freq, throughput)
        self.clean_frame = None  # (real_freq, output) at the highest clean freq
        self.fail_frame = None   # (real_freq, output) at the lowest failing freq

    # ---------- one hardware run ----------
    def _transfer(self, spi_freq):
        """Returns (output, elapsed, real_freq, aborted)."""
        process = self.args.process
        bus = SpiBus(spi_freq)
        chip = ImgPreprocessingASIC(spi=bus)
        real_freq = actual_spi_freq(bus, spi_freq)

        tpi.reset_asic(chip)

        if process == GRAYSOBEL:
            chip.set_graysobel_conf()
        elif process == SOBEL:
            chip.set_sobel_conf()
        elif process == GRAY:
            chip.set_gray_conf()
        elif process == BYPASS:
            chip.set_bypass_conf()

        stream = self.prep.array_input_image
        output = []
        aborted = False
        n_transfers = 0

        try:
            if process in (GRAY, BYPASS):
                payload = b"".join(int(p, 2).to_bytes(3, "little") for p in stream)
                t0 = time.perf_counter()
                received, _ = chip.transmit_data(payload)
                elapsed = time.perf_counter() - t0

                if process == GRAY:
                    output = [received[i] for i in range(0, len(received), 3)]
                else:
                    output = [int.from_bytes(received[i:i + 3], "little")
                              for i in range(0, len(received), 3)]
            else:
                # Sobel: time ONLY each get_processed_pixel call (like the TT06
                # measurement), not the whole Python loop. elapsed is the sum of
                # the per-transfer times, so the reported throughput reflects the
                # chip+SPI transfer rate, comparable to the TT06 number, without
                # the loop's Python overhead (enumerate, int(), append, etc.).
                pixel_times = []
                wall0 = time.perf_counter()   # only for the abort timeout

                for i, px in enumerate(stream[0]):
                    d = int(px, 2)
                    t0 = time.perf_counter()
                    rx = chip.get_processed_pixel(d, 5)
                    pixel_times.append(time.perf_counter() - t0)
                    if i == 8:
                        output.append(int.from_bytes(rx[3:], "little"))

                for ind, window in enumerate(stream[1:]):
                    for i, px in enumerate(window[6:]):
                        d = int(px, 2)
                        t0 = time.perf_counter()
                        rx = chip.get_processed_pixel(d, 5)
                        pixel_times.append(time.perf_counter() - t0)
                        if i == 2:
                            output.append(int.from_bytes(rx[3:], "little"))

                    if ind % 5000 == 0:
                        if time.perf_counter() - wall0 > self.args.max_seconds:
                            print(f"    ABORT: exceeded {self.args.max_seconds:.0f} s "
                                  f"at window {ind}")
                            aborted = True
                            break
                        if ind and ind % 20000 == 0:
                            print(f"    ... {ind} windows")

                # Sum of per-transfer times = TT06-style measurement.
                # n_transfers counts every get_processed_pixel (SPI transaction),
                # matching the TT06's 1/average_pixel_time metric. Reporting
                # len(output)/elapsed instead would divide OUTPUT pixels (~1 per
                # 3 transfers, due to the sliding window) by the transfer time,
                # giving ~1/3 the value and NOT comparable to the TT06.
                elapsed = sum(pixel_times) if pixel_times else 0.0
                n_transfers = len(pixel_times)
        finally:
            chip.cleanup()

        # n_count: what 'elapsed' spans. For sobel it's the number of SPI
        # transfers (like the TT06's 1/average_pixel_time); for gray/bypass
        # it's len(output).
        n_count = n_transfers if process in (GRAYSOBEL, SOBEL) else len(output)
        return output, elapsed, real_freq, aborted, n_count

    # ---------- measure + log one point ----------
    def measure(self, requested, tag=""):
        """
        Run at `requested`, average over --repeats, log to CSV.

        Returns (real_freq, throughput, diff) or None when the requested value
        quantised onto a frequency that was already measured.
        """
        thr_runs, diff_runs, real_freq = [], [], requested

        for _ in range(self.args.repeats):
            output, elapsed, real_freq, aborted, n_count = self._transfer(requested)
            if aborted or elapsed <= 0:
                thr_runs.append(0.0)
                diff_runs.append(int(self.reference.size))
            else:
                thr_runs.append(n_count / elapsed)
                diff_runs.append(difference_score(output, self.reference))

        throughput = sum(thr_runs) / len(thr_runs)
        diff = sum(diff_runs) / len(diff_runs)

        if real_freq in self.logged:
            _prev_thr, prev_diff = self.logged[real_freq]
            print(f"  {tag}[req {requested/1e6:6.3f} MHz] quantised to "
                  f"{real_freq/1e6:.3f} MHz, already measured "
                  f"(diff={prev_diff:.0f}), skipping")
            return None

        self.logged[real_freq] = (throughput, diff)
        self.writer.writerow([self.args.asic_freq, self.args.process, real_freq,
                              round(throughput, 2), round(diff, 2)])
        self.fh.flush()

        clean = diff <= self.args.diff_limit
        flag = "" if clean else "  <-- MISMATCH"
        print(f"  {tag}[req {requested/1e6:6.3f} MHz | real {real_freq/1e6:6.3f} MHz] "
              f"throughput = {throughput/1e3:8.3f} kpx/s   diff = {diff:.0f}{flag}")

        if clean and (self.best_clean is None or real_freq > self.best_clean[0]):
            self.best_clean = (real_freq, throughput)
            self.clean_frame = (real_freq, output)

        # Keep the lowest failing frequency: that is the one adjacent to the
        # boundary, and the interesting one to look at next to the clean frame.
        if not clean and (self.fail_frame is None or real_freq < self.fail_frame[0]):
            self.fail_frame = (real_freq, output)

        return real_freq, throughput, diff

    # ---------- coarse pass ----------
    def coarse(self, spi_freqs):
        """Climb until the first mismatch. Returns (lo_clean, hi_fail) in Hz."""
        lo_clean = None
        for requested in spi_freqs:
            result = self.measure(requested)
            if result is None:
                continue
            real_freq, _thr, diff = result
            if diff <= self.args.diff_limit:
                lo_clean = real_freq
            else:
                return lo_clean, real_freq
        return lo_clean, None

    # ---------- bisection ----------
    def refine(self, lo, hi):
        """
        Bisect the clean/broken boundary between lo (clean) and hi (failing).

        Stops when the bracket is below --refine-resolution, or when the
        midpoint quantises onto an already measured frequency, which means the
        SPI divider cannot produce anything strictly between lo and hi.
        """
        print(f"\n--- refining between {lo/1e6:.3f} MHz (clean) and "
              f"{hi/1e6:.3f} MHz (failing) ---")

        iteration = 0
        while hi - lo > self.args.refine_resolution:
            iteration += 1
            mid = (lo + hi) // 2
            if mid <= lo or mid >= hi:
                print("  midpoint collapsed onto a bracket edge, stopping")
                break

            result = self.measure(mid, tag=f"refine {iteration}: ")
            if result is None:
                print("  quantisation prevents further subdivision, stopping")
                break

            real_freq, _thr, diff = result

            # The programmed clock can land outside the requested midpoint, so
            # use the real coordinate and require the interval to shrink.
            if diff <= self.args.diff_limit:
                if real_freq <= lo:
                    print("  clean point did not advance the lower bound, stopping")
                    break
                lo = min(real_freq, hi)
            else:
                if real_freq >= hi:
                    print("  failing point did not lower the upper bound, stopping")
                    break
                hi = max(real_freq, lo)

        print(f"  boundary: clean up to {lo/1e6:.3f} MHz, fails at {hi/1e6:.3f} MHz "
              f"(gap {(hi-lo)/1e3:.1f} kHz)")
        return lo, hi


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Sweep SPI frequency, log throughput and diff.")
    ap.add_argument("--asic-freq", type=float, default=None,
                    help="ASIC clock in MHz. Must match what the commander is driving.")
    ap.add_argument("--process", type=int, default=None, choices=[0, 1, 2, 3],
                    help="0=gray+sobel, 1=sobel, 2=gray, 3=bypass")
    ap.add_argument("--spi-list", type=str, default=None,
                    help="Comma separated SPI frequencies in Hz. Default: scaled sweep.")
    ap.add_argument("--steps", type=int, default=5,
                    help="Interpolation points per interval of the scaled sweep.")
    ap.add_argument("--repeats", type=int, default=1,
                    help="Runs averaged per SPI frequency.")
    ap.add_argument("--csv", type=str, default="throughput_measurements.csv")
    ap.add_argument("--diff-limit", type=int, default=2,
                    help="A point counts as clean while its diff stays at or below this.")
    ap.add_argument("--refine-resolution", type=float, default=10_000,
                    help="Stop bisecting once the bracket is narrower than this, in Hz. "
                         "The SPI divider usually hits its own floor first.")
    ap.add_argument("--probe-grid", type=str, default=None,
                    help="Instead of measuring, list the achievable SPI clocks "
                         "in a range. Format: START,STOP in Hz.")
    ap.add_argument("--no-refine", action="store_true",
                    help="Skip the bisection stage.")
    ap.add_argument("--max-seconds", type=float, default=600.0,
                    help="Per-run watchdog for the windowed Sobel modes.")
    ap.add_argument("--dedupe", action="store_true",
                    help="When sorting, keep only the latest row per "
                         "(process, ASIC freq, SPI freq).")
    ap.add_argument("--no-show", action="store_true",
                    help="Save the frames without opening a window. Use this "
                         "over SSH without X forwarding.")
    args = ap.parse_args()

    if args.probe_grid:
        start, stop = (float(x) for x in args.probe_grid.split(","))
        probe_grid(start, stop)
        return

    if args.asic_freq is None or args.process is None:
        ap.error("--asic-freq and --process are required unless --probe-grid is used")

    name = tpi.PROC_NAME[args.process]

    if args.spi_list:
        spi_freqs = [int(float(x)) for x in args.spi_list.split(",")]
    else:
        spi_freqs = scaled_spi_frequencies(args.asic_freq, args.steps)

    print(f"ASIC clock : {args.asic_freq} MHz  (set on the commander, not here)")
    print(f"Process    : {name}")
    print(f"SPI points : {len(spi_freqs)}  "
          f"[{spi_freqs[0]/1e6:.2f} .. {spi_freqs[-1]/1e6:.2f} MHz]")

    # Prepared once: building the 3x3 window stream is the slowest part of the
    # whole script and does not depend on the SPI frequency.
    print("\nPreparing input stream ...")
    prep = tpi.ImagePrep(tpi.IMG_PATH, args.process)
    print(f"  {len(prep.array_input_image)} elements")

    print("Computing software reference ...")
    reference = build_reference(args.process, prep)
    print(f"  {reference.size} reference pixels")

    write_header = not os.path.exists(args.csv)
    with open(args.csv, "a", newline="") as fh:
        writer = csv.writer(fh)
        if write_header:
            writer.writerow(HEADER)
            fh.flush()

        sweeper = Sweeper(args, prep, reference, writer, fh)

        print("\n--- coarse pass ---")
        lo, hi = sweeper.coarse(spi_freqs)

        if hi is None:
            print("\nNo mismatch across the whole sweep. "
                  "The limit is above the highest point tested.")
        elif lo is None:
            print("\nThe very first frequency already mismatches. "
                  "Nothing to bisect - lower the start of the sweep.")
        elif not args.no_refine:
            sweeper.refine(lo, hi)

    if sweeper.best_clean:
        f, thr = sweeper.best_clean
        print(f"\nHighest clean point: {f/1e6:.3f} MHz SPI, "
              f"{thr/1e3:.3f} kpx/s at {args.asic_freq} MHz ASIC")

    # Sort after closing the file so the rewrite cannot race the appends.
    sort_csv(args.csv, dedupe=args.dedupe)

    print("\n--- figures ---")
    save_frames(sweeper, args)


if __name__ == "__main__":
    main()