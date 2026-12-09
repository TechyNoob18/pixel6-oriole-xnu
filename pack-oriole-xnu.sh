#!/bin/bash
# Package a downloaded kernel.macho + kernel.macho.adt into test.sparse and uefi-test-boot.img
# RAM-only test via `fastboot boot` - NEVER runs fastboot flash.

set -euo pipefail

HWINFO_DIR="/home/parrot/pixel6_hwinfo"
DEFAULT_DOWNLOAD="${HOME}/Downloads/kernel.macho"
DEFAULT_LOCAL="${HWINFO_DIR}/out/oriole/kernel.macho"
ADT_PATH="${HWINFO_DIR}/out/oriole/kernel.macho.adt"
SPARSE_OUT="${HWINFO_DIR}/test.sparse"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    echo "Usage: $0 [kernel.macho] [ramdisk.img]"
    echo "  Defaults: ${DEFAULT_DOWNLOAD} or ${DEFAULT_LOCAL}"
    exit 0
fi

if [[ -n "${1:-}" ]]; then
    KERNEL_MACHO="$1"
elif [[ -f "${DEFAULT_DOWNLOAD}" ]]; then
    KERNEL_MACHO="${DEFAULT_DOWNLOAD}"
else
    KERNEL_MACHO="${DEFAULT_LOCAL}"
fi

RAMDISK_PATH="${2:-}"

if [[ ! -f "${KERNEL_MACHO}" ]]; then
    echo "ERROR: kernel.macho not found: ${KERNEL_MACHO}" >&2
    echo "Pass the downloaded kernel.macho path as argument 1, e.g.:" >&2
    echo "  $0 ~/Downloads/kernel.macho" >&2
    exit 1
fi

if [[ ! -f "${ADT_PATH}" ]]; then
    echo "ERROR: ADT not found: ${ADT_PATH}" >&2
    echo "Generate it first: python3 ${HWINFO_DIR}/make-oriole-adt.py -o ${ADT_PATH}" >&2
    exit 1
fi

if [[ -n "${RAMDISK_PATH}" && ! -f "${RAMDISK_PATH}" ]]; then
    echo "ERROR: Ramdisk not found: ${RAMDISK_PATH}" >&2
    exit 1
fi

echo "[INFO] Packing AKSPRS01 sparse image:"
echo "  Kernel : ${KERNEL_MACHO}"
echo "  ADT    : ${ADT_PATH}"
[[ -n "${RAMDISK_PATH}" ]] && echo "  Ramdisk: ${RAMDISK_PATH}"

python3 - "${KERNEL_MACHO}" "${ADT_PATH}" "${SPARSE_OUT}" "${RAMDISK_PATH}" << 'PYEOF'
import struct, sys

kernel_path, adt_path, out_path, ramdisk_path = sys.argv[1:5]

with open(kernel_path, "rb") as f:
    kernel = f.read()

if len(kernel) < 32:
    sys.exit("ERROR: kernel.macho too small")

magic = struct.unpack("<I", kernel[:4])[0]
if magic != 0xFEEDFACF:
    sys.exit(f"ERROR: Not a 64-bit Mach-O (magic=0x{magic:08x}, expected 0xfeedfacf)")

with open(adt_path, "rb") as f:
    adt = f.read()

ramdisk = b""
if ramdisk_path:
    with open(ramdisk_path, "rb") as f:
        ramdisk = f.read()

HDR_SZ = 112
flags = 0x3  # kernel + dtb
k_off = HDR_SZ
k_sz = len(kernel)
d_off = k_off + k_sz
d_sz = len(adt)
r_off = d_off + d_sz if ramdisk else 0
r_sz = len(ramdisk)
if ramdisk:
    flags |= 0x4

hdr = struct.pack(
    ">8sIIIIQQQQQQQQQIIII",
    b"AKSPRS01",
    1,       # version
    flags,   # flags
    0,       # compression: 0 (uncompressed, ready for OrioleBootStartKernel)
    HDR_SZ,
    k_off, k_sz, k_sz,
    d_off, d_sz, d_sz,
    r_off, r_sz, r_sz,
    0, 0, 0, 0
)

with open(out_path, "wb") as f:
    f.write(hdr)
    f.write(kernel)
    f.write(adt)
    if ramdisk:
        f.write(ramdisk)

total = HDR_SZ + k_sz + d_sz + r_sz
print(f"[INFO] Wrote {out_path} ({total} bytes: kernel={k_sz}, dtb={d_sz}, ramdisk={r_sz})")
PYEOF

echo "[INFO] Running package-uefi-test.sh..."
"${HWINFO_DIR}/package-uefi-test.sh"

echo
echo "[INFO] Ready for RAM-only test:"
echo "  fastboot boot ${HWINFO_DIR}/out/oriole/uefi-test-boot.img"
