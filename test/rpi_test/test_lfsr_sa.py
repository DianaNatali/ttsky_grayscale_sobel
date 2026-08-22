#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_lfsr_sa.py - LFSR + Signature Analyzer BIST using the Pi driver class
=========================================================================
Imports `SpiBus` / `ImgPreprocessingASIC` from test_gray_sobel.py and adds the
only missing pieces: the correct sequence, the golden model, and the checks.

Self-contained: the only dependency is the driver module (spidev + gpiozero).
The golden model (LFSR / gray-scale / MISR) is transcribed from the RTL below.
(Optional: rpi_lfsr_sa_test.py has the same model plus a chip simulator to test
all of this without hardware, but this script does not need it.)

Usage (keep this file next to test_gray_sobel.py on the Raspberry Pi):
    python3 test_lfsr_sa.py
    python3 test_lfsr_sa.py --seed 0xF37571 --stop 0x6AE280 --runs 3
    python3 test_lfsr_sa.py --sa-spi              # also run SA with SPI pixels

What it does differently from `echo_lfsr_sa()`:
  1. Does NOT apply _swap(): spi_transfer(v, 3) already sends bytes little-
     endian, which is exactly the order spi_control.sv expects. The extra swap
     would load the value with the bytes reversed.
  2. Loads seed/stop as 3 bytes (with 6, the padding word overwrites the
     register) and verifies them by readback before running.
  3. Clears the SA (sa_clear) BEFORE starting, otherwise the signature carries
     over from the previous run.
  4. Checks lfsr_done == 0 before enabling the LFSR (if it is 1 at start there
     was a reset after loading stop_reg, or seed == stop).
  5. Compares the signature against the expected value computed from the RTL.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from test_gray_sobel import ImgPreprocessingASIC, SpiBus

MASK24 = 0xFFFFFF


# ---------------------------------------------------------------------------
# Golden model: transcription of the RTL (LFSR.sv, gray_scale_core.sv,
# signature_analyzer.sv). This is what the chip's output is compared against.
# ---------------------------------------------------------------------------
def lfsr_next(state: int) -> int:
    """LFSR.sv: lfsr_out <= {lfsr_out[22:0], lfsr_out[12] ^~ lfsr_out[3]}"""
    fb = (~(((state >> 12) & 1) ^ ((state >> 3) & 1))) & 1
    return ((state << 1) & MASK24) | fb


def gray8(px24: int) -> int:
    """gray_scale_core.sv: (r>>2)+(r>>5)+(g>>1)+(g>>4)+(b>>4)+(b>>5), 8 bits."""
    r, g, b = (px24 >> 16) & 0xFF, (px24 >> 8) & 0xFF, px24 & 0xFF
    return ((r >> 2) + (r >> 5) + (g >> 1) + (g >> 4) + (b >> 4) + (b >> 5)) & 0xFF


def misr(values, init: int = 0) -> int:
    """signature_analyzer.sv: sig <= {sig[22:0],1'b0} ^ {16'b0, data_i}"""
    sig = init & MASK24
    for v in values:
        sig = ((sig << 1) & MASK24) ^ (v & 0xFF)
    return sig


def predict_lfsr_sa(seed: int, stop: int, max_steps: int = 1 << 22) -> dict:
    """Expected steps and signature of the BIST with select = gray only.

    The seed does NOT enter the SA (lfsr_rdy_o only goes high on the first
    shift) and the stop value DOES enter (rdy is still high on the cycle the
    LFSR freezes).
    """
    seq, state = [], seed & MASK24
    stop &= MASK24
    reached = False
    for _ in range(max_steps):
        state = lfsr_next(state)
        seq.append(state)
        if state == stop:
            reached = True
            break
        if state == (seed & MASK24):      # wrapped around: stop not in the cycle
            break
    px = [gray8(s) for s in seq]
    return {"reached": reached, "steps": len(seq), "signature": misr(px),
            "sequence": seq, "pixels": px}


# ---------------------------------------------------------------------------
# Primitives on the ASIC object
# ---------------------------------------------------------------------------
def wr(asic, value):
    """Write a 24-bit word (3 bytes = 1 SPI word). Write only."""
    asic.spi_bus.spi_transfer(int(value) & MASK24, 3)


def xf(asic, value):
    """Write a word and read the response to THAT word (word + dummy).

    sdo_register loads data_tx only on the first falling edge of the next word,
    so 6 bytes are sent and the response is in [3:]. Note: the zero dummy is
    ALSO written to the chip.
    """
    rx = asic.spi_bus.spi_transfer(int(value) & MASK24, 6)
    return int.from_bytes(rx[3:6], "little")


def load_seed_stop(asic, seed, stop, verify=True, settle=1e-3):
    """Load seed_reg and stop_reg (and optionally read them back).

    The readback uses mux 3'b010 -> requires sa_en=0 and lfsr_mode_sel=0. Since
    the read's dummy word leaves the register at 0, it is reloaded with 3 bytes.
    """
    rb_seed = rb_stop = None
    asic.seed_stop.off()
    time.sleep(settle)
    if verify:
        rb_seed = xf(asic, seed)
    wr(asic, seed)
    asic.seed_stop.on()
    time.sleep(settle)
    if verify:
        rb_stop = xf(asic, stop)
    wr(asic, stop)
    asic.seed_stop.off()
    time.sleep(settle)
    return rb_seed, rb_stop


def sa_clear_pulse(asic, settle=1e-3):
    asic.sa_clear.on()
    time.sleep(settle)
    asic.sa_clear.off()
    time.sleep(settle)


def run_lfsr_sa(asic, seed, stop, timeout_s=2.0, verify=True, verbose=False):
    """Run the BIST and return (signature_read, signature_expected, steps)."""
    if seed == stop:
        raise RuntimeError("seed and stop must differ (lfsr_done is born at 1)")
    model = predict_lfsr_sa(seed, stop)
    if not model["reached"]:
        raise RuntimeError(f"the LFSR never reaches stop=0x{stop:06X} from "
                           f"seed=0x{seed:06X}: lfsr_done would never go high")
    steps, expected = model["steps"], model["signature"]
    print(f"  model: {steps} steps, expected signature 0x{expected:06X}")
    if verbose:
        for i, (s, p) in enumerate(zip(model["sequence"][:16], model["pixels"][:16])):
            print(f"    step {i+1:3d}: lfsr=0x{s:06X} gray=0x{p:02X}")

    # 1. datapath: gray only, LFSR feeding the pipeline.
    #    sa_en=0 for now so the output mux is the configuration one.
    asic.set_gray_conf()
    asic.sa_en.off()
    asic.LFSR_enable.on()
    asic.lfsr_mode_sel.off()
    asic.lfsr_en_i.off()
    asic.frame_done.off()
    asic.sa_clear.off()
    time.sleep(1e-3)

    # 2. load seed and stop (with readback)
    rb_seed, rb_stop = load_seed_stop(asic, seed, stop, verify=verify)
    if verify:
        print(f"  readback: seed=0x{rb_seed:06X} stop=0x{rb_stop:06X}")
        if rb_seed != seed or rb_stop != stop:
            raise RuntimeError(f"load failed: seed 0x{rb_seed:06X} != "
                               f"0x{seed:06X} or stop 0x{rb_stop:06X} != 0x{stop:06X}")

    # 3. SA: enable and clear -> mux 3'b110
    asic.sa_en.on()
    time.sleep(1e-3)
    sa_clear_pulse(asic)
    asic.print_status()
    if asic.lfsr_done.value:
        raise RuntimeError("lfsr_done is already 1 before starting: stop_reg "
                           "ended at 0 (reset after loading?) or seed == stop")

    # 4. run the LFSR until lfsr_done
    asic.lfsr_en_i.on()
    t0 = time.perf_counter()
    polls = 0
    while not asic.lfsr_done.value:
        if time.perf_counter() - t0 > timeout_s:
            asic.lfsr_en_i.off()
            raise RuntimeError(f"timeout waiting for lfsr_done ({polls} polls): "
                               "check the chip clock and uio_in[2]")
        polls += 1
        time.sleep(2e-4)
    waited = time.perf_counter() - t0
    asic.lfsr_en_i.off()          # explicit stop: enables the signature output
    time.sleep(1e-3)
    print(f"  lfsr_done=1 after {waited*1e3:.2f} ms ({polls} polls)")

    # 5. read the signature and clear the SA for the next run
    signature = xf(asic, 0)
    sa_clear_pulse(asic)
    return signature, expected, steps


def run_sa_spi(asic, pixels=None, verbose=False):
    """SA with pixels entered over SPI (LFSR off, mux 3'b100)."""
    if pixels is None:
        pixels = [0x123456, 0x00FF00, 0xFFFFFF, 0x0000FF, 0x808080,
                  0x6B57A6, 0xABCDEF, 0x010203]
    expected = misr([gray8(p) for p in pixels])
    print(f"  model: {len(pixels)} pixels, expected signature 0x{expected:06X}")

    asic.set_gray_conf()
    asic.LFSR_enable.off()
    asic.lfsr_en_i.off()
    asic.lfsr_mode_sel.off()
    asic.frame_done.off()
    asic.sa_en.on()
    time.sleep(1e-3)
    sa_clear_pulse(asic)

    for p in pixels[:-1]:
        wr(asic, p)
    asic.frame_done.on()          # push the signature out via mux 3'b100
    time.sleep(1e-3)
    signature = xf(asic, pixels[-1])   # last pixel + read dummy
    asic.frame_done.off()
    sa_clear_pulse(asic)
    return signature, expected


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("Usage:")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=lambda x: int(x, 0), default=0xF37571)
    ap.add_argument("--stop", type=lambda x: int(x, 0), default=0x6AE280)
    ap.add_argument("--spi-hz", type=int, default=1_000_000)
    ap.add_argument("--runs", type=int, default=1,
                    help="BIST repetitions (the signature must repeat)")
    ap.add_argument("--timeout", type=float, default=2.0)
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the seed/stop readback")
    ap.add_argument("--sa-spi", action="store_true",
                    help="also run the SA with pixels over SPI")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    seed, stop = args.seed & MASK24, args.stop & MASK24

    bus = SpiBus(freq=args.spi_hz)
    asic = ImgPreprocessingASIC(spi=bus)
    print(f"[i] SPI {args.spi_hz/1e6:g} MHz mode {bin(bus.spi.mode)}  "
          f"seed=0x{seed:06X} stop=0x{stop:06X}")

    failures = 0
    try:
        signatures = []
        for run in range(args.runs):
            print(f"\n=== LFSR + SA (run {run+1}/{args.runs}) ===")
            try:
                sig, exp, steps = run_lfsr_sa(asic, seed, stop,
                                              timeout_s=args.timeout,
                                              verify=not args.no_verify,
                                              verbose=args.verbose)
                signatures.append(sig)
                ok = sig == exp
                print(f"  chip signature 0x{sig:06X} / expected 0x{exp:06X} -> "
                      f"{'PASS' if ok else 'FAIL'}")
                if not ok:
                    d = sig ^ exp
                    print(f"    XOR 0x{d:06X} ({bin(d).count('1')} bits differ)")
                    failures += 1
            except RuntimeError as exc:
                print(f"  FAIL: {exc}")
                failures += 1
        if len(set(signatures)) > 1:
            print(f"\n[!] signatures not repeatable across runs: "
                  f"{[f'0x{s:06X}' for s in signatures]}")
            failures += 1

        if args.sa_spi:
            print("\n=== SA with pixels over SPI ===")
            sig, exp = run_sa_spi(asic, verbose=args.verbose)
            ok = sig == exp
            print(f"  chip signature 0x{sig:06X} / expected 0x{exp:06X} -> "
                  f"{'PASS' if ok else 'FAIL'}")
            if not ok:
                failures += 1
    except KeyboardInterrupt:
        print("\n[!] interrupted")
        failures += 1
    finally:
        try:
            asic.lfsr_en_i.off()
            asic.sa_en.off()
        except Exception:
            pass
        asic.cleanup()

    print(f"\n--- {'ALL OK' if not failures else str(failures) + ' failure(s)'} ---")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())