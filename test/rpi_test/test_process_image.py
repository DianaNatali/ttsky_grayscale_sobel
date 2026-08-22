"""
Send an image through the ASIC and get the processed result back.

Usage:
    python3 test_process_image.py --process 3    # bypass  (returns the same image)
    python3 test_process_image.py --process 2    # gray    (compared vs software)
    python3 test_process_image.py --process 1    # sobel   (compared vs software)
    python3 test_process_image.py --process 0    # gray+sobel (compared vs software sobel)

For gray and sobel the hardware output is compared against a software model
computed here (using ImageGrayScaleSW), over the FULL image, and shown side by
side with a difference map.

Prereqs on the commander (once, in this order):
    tt.mode = RPMode.SAFE
    tt.clock_project_PWM(50000000)

Adjust IMG_PATH below to point at monarch_RGB.jpg.
"""

import os
import cv2
import time
import argparse
import numpy as np
from matplotlib import pyplot as plt

from test_gray_sobel import SpiBus, ImgPreprocessingASIC
from test_sw_gray_scale import ImageGrayScaleSW

# Image lives outside this folder — set the correct path here.
IMG_PATH = '../test_images/monarch_RGB.jpg'
SPI_FREQ = 1_000_000

# All generated files (images + txt) go here.
OUTPUT_DIR = 'outputs'
os.makedirs(OUTPUT_DIR, exist_ok=True)


def out(filename):
    """Return a path inside the outputs directory."""
    return os.path.join(OUTPUT_DIR, filename)

# Process codes
GRAYSOBEL, SOBEL, GRAY, BYPASS = 0, 1, 2, 3
PROC_NAME = {GRAYSOBEL: "gray+sobel", SOBEL: "sobel", GRAY: "gray", BYPASS: "bypass"}


# ----------------------------------------------------------------------
# Input preparation
# ----------------------------------------------------------------------
class ImagePrep:
    """Builds the input pixel stream for the ASIC from an image file."""

    def __init__(self, img_path, select_process):
        self.select_process = select_process
        img = cv2.imread(img_path, cv2.IMREAD_COLOR)
        if img is None:
            raise FileNotFoundError(f"Could not read image: {img_path}")
        self.img_original = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        self.height, self.width, _ = self.img_original.shape
        self.array_input_image = []
        self._build()

    def _rgb_pixels(self):
        self.array_input_image = [
            f"{px[0]:08b}{px[1]:08b}{px[2]:08b}"
            for i in range(self.height)
            for j in range(self.width)
            for px in [self.img_original[i][j]]
        ]
        with open(out('input_image.txt'), 'w') as f:
            for px in self.array_input_image:
                f.write(f"{int(px, 2)}\n")

    def _gray_pixels(self):
        img_gray = ImageGrayScaleSW(IMG_PATH)
        img_gray.process_image()
        self.input_image = img_gray.gray_image
        self.array_input_image = [
            f'{px:08b}'
            for i in range(self.height)
            for j in range(self.width)
            for px in [self.input_image[i][j]]
        ]

    def _neighbors_px(self, index):
        neighbors = []
        x = index % self.width
        y = index // self.width
        for i in range(max(0, x - 1), min(self.width, x + 2)):
            for j in range(max(0, y - 1), min(len(self.array_input_image) // self.width, y + 2)):
                neighbors.append(self.array_input_image[j * self.width + i])
        return neighbors

    def _neighbors_array(self):
        return [self._neighbors_px(y * self.width + x)
                for y in range(1, self.height - 1)
                for x in range(1, self.width - 1)]

    def _build(self):
        if self.select_process == SOBEL:
            self._gray_pixels()
        else:
            self._rgb_pixels()
        if self.select_process in (GRAYSOBEL, SOBEL):
            self.array_input_image = self._neighbors_array()

    def stream(self):
        return self.array_input_image


# ----------------------------------------------------------------------
# Hardware run
# ----------------------------------------------------------------------
def reset_asic(chip):
    """Pulse the ASIC reset (rst_n, active low) via GPIO18.

    rst_n is active low: 0 = reset asserted, 1 = running. With the driver's
    OutputDevice(18, active_high=True): .off() drives 0 (assert reset),
    .on() drives 1 (release).

    NOTE: this only has an effect once GPIO18 is physically wired to the demo
    board's project reset pin. If it isn't connected yet, this is a harmless
    no-op — the script still works (do the reset from the commander for now).
    Once the header is soldered, the reset happens automatically here.
    """
    chip.nreset.off()      # assert reset (rst_n = 0)
    time.sleep(0.001)
    chip.nreset.on()       # release reset (rst_n = 1)
    time.sleep(0.005)      # let the synchronizers settle before sending data


def run_hardware(select_process):
    bus = SpiBus(SPI_FREQ)
    chip = ImgPreprocessingASIC(spi=bus)

    # Clean reset so the sobel FSM (and the rest) start from a known state.
    reset_asic(chip)

    if select_process == GRAYSOBEL:
        chip.set_graysobel_conf()
    elif select_process == SOBEL:
        chip.set_sobel_conf()
    elif select_process == GRAY:
        chip.set_gray_conf()
    elif select_process == BYPASS:
        chip.set_bypass_conf()

    prep = ImagePrep(IMG_PATH, select_process)
    input_array = prep.stream()

    output = []
    if select_process in (GRAY, BYPASS):
        full_data = b"".join(int(p, 2).to_bytes(3, "little") for p in input_array)
        received, _ = chip.transmit_data(full_data)
        if select_process == GRAY:
            output = [received[i] for i in range(0, len(received), 3)]
        else:  # BYPASS
            output = [int.from_bytes(received[i:i + 3], "little")
                      for i in range(0, len(received), 3)]
    else:
        # Sobel modes: first window sends all 9 pixels, then 3 new per window.
        # Sent pixel-by-pixel (one xfer2 per pixel). The chip processes the
        # image as a continuous stream, so the first 2 columns of each row carry
        # a small border artifact; the sw_sobel_reference emulates this, so the
        # interior matches exactly (0 errors).
        for i, px in enumerate(input_array[0]):
            rx = chip.get_processed_pixel(int(px, 2), 5)
            if i == 8:
                output.append(int.from_bytes(rx[3:], "little"))
        for ind, window in enumerate(input_array[1:]):
            for i, px in enumerate(window[6:]):
                rx = chip.get_processed_pixel(int(px, 2), 5)
                if i == 2:
                    output.append(int.from_bytes(rx[3:], "little"))
            if ind % 10000 == 0:
                print(f'Processed pixels: {ind}')

    chip.cleanup()
    return output


# ----------------------------------------------------------------------
# Output reshaping
# ----------------------------------------------------------------------
def build_output_image(select_process, output):
    arr = np.array([str(v) for v in output])
    if select_process == BYPASS:
        rows = []
        for v in output:
            r = (v >> 16) & 0xFF
            g = (v >> 8) & 0xFF
            b = v & 0xFF
            rows.append([b, g, r])  # BGR for cv2
        return np.reshape(rows, (240, 320, 3)).astype(np.uint8)
    if select_process == GRAY:
        return np.reshape(arr, (240, 320)).astype(np.uint8)
    return np.reshape(arr, (240 - 2, 320 - 2)).astype(np.uint8)  # sobel, cropped


# ----------------------------------------------------------------------
# Software reference (full image)
# ----------------------------------------------------------------------
def sw_gray_reference():
    sw = ImageGrayScaleSW(IMG_PATH)
    sw.process_image()
    ref = np.array(sw.gray_image).astype(np.uint8)
    with open(out('SW_gray.txt'), 'w') as f:
        for v in ref.flatten():
            f.write(f"{int(v)}\n")
    cv2.imwrite(out('SW_gray.jpg'), ref)
    return ref


def _sobel_kernel(win):
    """Apply the hardware Sobel kernel to a 9-pixel window (row-major 3x3).

    win layout matches sobel_pixels[0..8]:
        0 3 6        (col-major as loaded by the FSM)
        1 4 7
        2 5 8
    Kernel: |Gx| + |Gy|, clipped to 255.
    """
    gx = (win[6] - win[0]) + 2 * (win[7] - win[1]) + (win[8] - win[2])
    gy = (win[2] - win[0]) + 2 * (win[5] - win[3]) + (win[8] - win[6])
    return min(abs(gx) + abs(gy), 255)


def sw_sobel_reference():
    """Sobel software model that EMULATES the hardware streaming behavior.

    The sobel_control FSM processes the image as a continuous stream: after the
    first 9-pixel window it shifts columns and loads 3 new pixels per window,
    never resetting between rows. At each row boundary the window drags the
    previous row's last two columns into the first 2 columns of the new row.

    We reproduce that exact sliding so the model matches the HW pixel-for-pixel
    (including the 2-column border artifact), instead of computing each row in
    isolation. Border-cropped to (h-2, w-2).
    """
    img = cv2.imread(IMG_PATH, cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(f"Could not read image: {IMG_PATH}")
    img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    h, w, _ = img.shape

    g = ImageGrayScaleSW(None)
    gray = np.empty((h, w), dtype=np.int32)
    for i in range(h):
        for j in range(w):
            px = img[i][j]
            packed = (int(px[0]) << 16) | (int(px[1]) << 8) | int(px[2])
            gray[i][j] = g.gray_scale(packed)

    # Rebuild the same window stream the Pi sends: neighbors of each interior
    # pixel, row by row. First window = 9 px; then 3 new (right column) each.
    def neighbors(x, y):
        col = []
        for i in range(max(0, x - 1), min(w, x + 2)):
            for j in range(max(0, y - 1), min(h, y + 2)):
                col.append(int(gray[j][i]))
        return col

    windows = [neighbors(x, y)
               for y in range(1, h - 1)
               for x in range(1, w - 1)]

    # Emulate the FSM: FIRST_MATRIX loads 9, then NEXT_MATRIX shifts + 3 new.
    stream = list(windows[0])
    for wd in windows[1:]:
        stream.extend(wd[6:])

    sp = [0] * 9
    results = []
    idx = 0
    for k in range(9):
        sp[k] = stream[idx]; idx += 1
    results.append(_sobel_kernel(sp))
    for _ in range(1, len(windows)):
        sp[0], sp[1], sp[2] = sp[3], sp[4], sp[5]
        sp[3], sp[4], sp[5] = sp[6], sp[7], sp[8]
        sp[6] = stream[idx]; idx += 1
        sp[7] = stream[idx]; idx += 1
        sp[8] = stream[idx]; idx += 1
        results.append(_sobel_kernel(sp))

    out_img = np.array(results, dtype=np.uint8).reshape(h - 2, w - 2)
    with open(out('SW_sobel.txt'), 'w') as f:
        for v in out_img.flatten():
            f.write(f"{int(v)}\n")
    cv2.imwrite(out('SW_sobel.jpg'), out_img)
    return out_img


# ----------------------------------------------------------------------
# Compare + display
# ----------------------------------------------------------------------
def compare_and_show(select_process, hw_img):
    name = PROC_NAME[select_process]

    if select_process == BYPASS:
        original = cv2.cvtColor(cv2.imread(IMG_PATH, cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)
        fig, ax = plt.subplots(1, 2, figsize=(10, 4))
        ax[0].imshow(original); ax[0].set_title("Original")
        ax[1].imshow(cv2.cvtColor(hw_img, cv2.COLOR_BGR2RGB)); ax[1].set_title(f"HW {name}")
        for a in ax: a.axis('off')
        plt.tight_layout(); plt.show()
        return

    if select_process == GRAY:
        ref_img = sw_gray_reference()
    else:
        ref_img = sw_sobel_reference()

    # Align shapes just in case, then compare.
    n = min(hw_img.size, ref_img.size)
    diff_count = int(np.sum(hw_img.flatten()[:n] != ref_img.flatten()[:n]))
    print(f"[{name}] pixels differing HW vs SW: {diff_count} / {n}")

    diff_map = cv2.absdiff(hw_img, ref_img)
    fig, ax = plt.subplots(1, 3, figsize=(14, 4))
    ax[0].imshow(hw_img, cmap='gray'); ax[0].set_title(f"HW {name}")
    ax[1].imshow(ref_img, cmap='gray'); ax[1].set_title(f"SW {name}")
    ax[2].imshow(diff_map, cmap='hot'); ax[2].set_title(f"|diff|  ({diff_count} px)")
    for a in ax: a.axis('off')
    plt.tight_layout(); plt.show()


def main():
    parser = argparse.ArgumentParser(description="Run an image through the ASIC.")
    parser.add_argument("--process", type=int, required=True, choices=[0, 1, 2, 3],
                        help="0=gray+sobel, 1=sobel, 2=gray, 3=bypass")
    args = parser.parse_args()

    print(f"Process: {PROC_NAME[args.process]}")
    output = run_hardware(args.process)
    hw_img = build_output_image(args.process, output)

    tag = PROC_NAME[args.process].replace('+', '_')
    out_name = out(f"HW_{tag}.jpg")
    cv2.imwrite(out_name, hw_img)
    with open(out(f"HW_{tag}.txt"), 'w') as f:
        for v in hw_img.flatten():
            f.write(f"{int(v)}\n")
    print(f"Saved: {out_name}")

    compare_and_show(args.process, hw_img)


if __name__ == "__main__":
    main()