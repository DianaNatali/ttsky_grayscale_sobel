"""Power vs VDD(core) sweep with the LFSR+SA BIST active during measurement.

Single process: imports the BIST directly from test_lfsr_sa (no subprocess, no
resource contention). At each voltage it runs the BIST (datapath active), then
reads current from the Keithley 2280S, giving power vs VDD with the datapath
switching, plus the minimum operating voltage (Vmin) where the BIST stops
passing.

R14 is removed, so the Keithley is the sole source of the core rail; VDDIO/VDDA
still come from the board (R13/R15), so SPI keeps working. Because R14 is out,
the core is sensitive to Keithley perturbations: use --no-setup to leave the
supply exactly as you configured it by hand and only change the voltage.

CSV: vdd_set, v_meas, i_meas, power_w, sig_hex, bist_pass
"""
import socket
import time
import csv
import argparse

from test_gray_sobel import SpiBus, ImgPreprocessingASIC
from test_lfsr_sa import run_lfsr_sa

KEITHLEY_IP = "192.168.9.114"
KEITHLEY_PORT = 5050

SEED = 0xF37571
STOP = 0xD5C501
I_LIMIT = 0.1
OVP = 2.0
SETTLE_S = 1.0
BIST_RETRIES = 3


class Keithley2280:
    def __init__(self, ip, port=5050, timeout=10.0):
        self.s = socket.create_connection((ip, port), timeout=timeout)
        self.s.settimeout(timeout)

    def cmd(self, c):
        self.s.sendall((c + "\n").encode())

    def query(self, c):
        self.cmd(c)
        buf = b""
        while not buf.endswith(b"\n"):
            buf += self.s.recv(256)
        return buf.decode().strip()

    def setup(self, i_limit, ovp):
        self.cmd(f"CURR {i_limit}")
        self.cmd(f"VOLT:PROT {ovp}")
        self.cmd("OUTP ON")

    def set_voltage(self, v):
        self.cmd(f"VOLT {v:.4f}")

    def measure(self):
        resp = self.query("READ?")
        parts = resp.split(",")
        i = float(parts[0].rstrip("A"))
        v = float(parts[1].rstrip("V"))
        return v, i

    def close_output(self):
        self.cmd("OUTP OFF")
        self.s.close()


def bist_active(chip, retries):
    """Run the BIST up to `retries` times; return (sig, passed) on first pass."""
    sig, passed = None, False
    for _ in range(retries):
        try:
            sig, expected, _ = run_lfsr_sa(chip, SEED, STOP,
                                           timeout_s=2.0, verify=True,
                                           verbose=False)
            passed = (sig == expected)
            if passed:
                return sig, True
        except RuntimeError:
            sig, passed = None, False
        time.sleep(0.3)
    return sig, passed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vmin", type=float, default=1.0)
    ap.add_argument("--vmax", type=float, default=1.9)
    ap.add_argument("--step", type=float, default=0.05)
    ap.add_argument("--csv", type=str, default="power_vs_vdd.csv",
                    help="output CSV; rows are appended, so running again at a "
                         "different --asic-freq adds to the same file")
    ap.add_argument("--settle", type=float, default=SETTLE_S)
    ap.add_argument("--no-setup", action="store_true",
                    help="don't touch Keithley config; only change voltage")
    ap.add_argument("--asic-freq", type=float, default=0,
                    help="ASIC project clock in Hz (recorded in the CSV); "
                         "set it to whatever you configured on the commander")
    args = ap.parse_args()

    bus = SpiBus(1_000_000)
    chip = ImgPreprocessingASIC(spi=bus)

    k = Keithley2280(KEITHLEY_IP, KEITHLEY_PORT)
    if not args.no_setup:
        k.setup(I_LIMIT, OVP)

    rows = []
    import os
    new_file = not os.path.exists(args.csv) or os.path.getsize(args.csv) == 0
    try:
        with open(args.csv, "a", newline="") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["vdd_set", "v_meas", "i_meas", "power_w", "sig_hex",
                            "bist_pass", "asic_freq_hz"])

            v = args.vmin
            while v <= args.vmax + 1e-9:
                k.set_voltage(v)
                time.sleep(args.settle)

                sig, passed = bist_active(chip, BIST_RETRIES)
                v_meas, i_meas = k.measure()
                power = v_meas * i_meas

                sig_str = f"0x{sig:06x}" if sig is not None else "none"
                w.writerow([f"{v:.3f}", f"{v_meas:.4f}", f"{i_meas:.6f}",
                            f"{power:.6f}", sig_str, int(passed),
                            f"{args.asic_freq:.0f}"])
                f.flush()
                print(f"VDD {v:.3f} V | {v_meas:.3f} V {i_meas*1e3:7.3f} mA "
                      f"| P {power*1e3:7.3f} mW | sig {sig_str} "
                      f"| {'PASS' if passed else 'FAIL'}"
                      f"{f' | {args.asic_freq/1e6:g} MHz' if args.asic_freq else ''}")
                rows.append((v, power, passed))
                v += args.step
    finally:
        if not args.no_setup:
            k.close_output()
        else:
            k.s.close()
        chip.cleanup()

    passing = [vd for vd, _, ok in rows if ok]
    if passing:
        print(f"\nVmin (lowest passing core voltage): {min(passing):.3f} V")
    else:
        print("\nBIST did not pass at any voltage.")
    print(f"CSV: {args.csv}")


if __name__ == "__main__":
    main()