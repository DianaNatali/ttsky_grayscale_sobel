# import cv2, numpy as np

# hw = cv2.imread("outputs/output_sobel.jpg", cv2.IMREAD_GRAYSCALE).astype(int)
# sw = cv2.imread("outputs/output_sobel_sw.jpg", cv2.IMREAD_GRAYSCALE).astype(int)

# d = np.abs(hw - sw)
# mask = d > 0
# ys, xs = np.where(mask)
# vals = d[mask]

# print(f"total diff: {mask.sum()} / {hw.size}  ({100*mask.sum()/hw.size:.2f}%)")
# print(f"magnitud: min={vals.min()} max={vals.max()} media={vals.mean():.2f}")
# print(f"solo +-1: {(vals<=1).sum()}   +-2: {((vals>1)&(vals<=2)).sum()}   >2: {(vals>2).sum()}")
# print()
# print(f"filas con diff: min={ys.min()} max={ys.max()}  (alto={hw.shape[0]})")
# print(f"cols con diff: min={xs.min()} max={xs.max()}  (ancho={hw.shape[1]})")
# h, w = hw.shape
# borde = ((ys==0)|(ys==h-1)|(xs==0)|(xs==w-1)).sum()
# print(f"diffs en borde exterior: {borde}")
# print(f"cols unicas con diff: {len(np.unique(xs))} de {w}")
# print(f"filas unicas con diff: {len(np.unique(ys))} de {h}")

import numpy as np
hw = np.loadtxt("outputs/output_sobel_hw.txt", dtype=int).reshape(238, 318)
sw = np.loadtxt("outputs/output_sobel_sw.txt", dtype=int).reshape(238, 318)
d = np.abs(hw - sw)
ys, xs = np.where(d > 0)
print(f"columnas con diff: {sorted(set(xs))}")
print(f"fuera de esas columnas: {(d[:, max(xs)+1:]>0).sum()}")