#!/bin/bash
# Package ORIOLE_UEFI.fd as a bootable Android boot.img for Pixel 6
# RAM-only test via `fastboot boot` - does NOT flash any partitions
#
# Prepends BootShim (with ARM64 kernel header) to UEFI FD
# Compresses with lz4 (legacy format) to stay under ~77 MB ABL limit
# Creates standard Android boot.img v4 with dummy ramdisk + AVB footer using mkbootimg + avbtool

set -euo pipefail

# Configuration
UEFI_FD="/home/parrot/edk2-oriole/edk2/Build/oriolePkg/DEBUG_GCC5/FV/ORIOLE_UEFI.fd"
BOOTSHIM="/tmp/Mu-Silicium/BootShim/BootShim.bin"
OUTPUT_DIR="/home/parrot/pixel6_hwinfo/out/oriole"
OUTPUT_IMG="${OUTPUT_DIR}/uefi-test-boot.img"
WRAPPED_FD="${OUTPUT_DIR}/orole-uefi-wrapped.bin"
COMPRESSED_KERNEL="${OUTPUT_DIR}/orole-uefi.lz4"
DUMMY_RAMDISK="${OUTPUT_DIR}/dummy-ramdisk.lz4"

# Pixel 6 boot image parameters (standard for Google devices)
BASE_ADDR=0x80000000
PAGE_SIZE=4096
KERNEL_OFFSET=0x00000000
RAMDISK_OFFSET=0x04000000
TAGS_OFFSET=0x03000000
HEADER_VERSION=4
BOARD="oriole"

# Kernel command line for macOS boot
CMDLINE="dart=0 nvme=no-ma amfi_get_out_of_my_way=1 -v serial=3 armcpu_self_ipi=1"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log_info() { echo -e "${GREEN}[INFO]${NC} $*"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*"; }

# Check prerequisites
if [[ ! -f "${UEFI_FD}" ]]; then
    log_error "UEFI FD not found: ${UEFI_FD}"
    log_info "Build it first: cd /home/parrot/pixel6_hwinfo && ./build-uefi.sh build"
    exit 1
fi

if [[ ! -f "${BOOTSHIM}" ]]; then
    log_error "BootShim not found: ${BOOTSHIM}"
    log_info "Build it: cd /tmp/Mu-Silicium/BootShim && make REQUIRES_KERNEL_HEADER=1 FD_BASE=0x88000000 FD_SIZE=0x400000"
    exit 1
fi

if ! command -v mkbootimg &> /dev/null; then
    log_error "mkbootimg not found. Install with: sudo apt install android-tools-mkbootimg"
    exit 1
fi

if ! command -v avbtool &> /dev/null; then
    log_error "avbtool not found. Install with: sudo apt install android-tools-avb"
    exit 1
fi

mkdir -p "${OUTPUT_DIR}"

# Get UEFI FD size
UEFI_SIZE=$(stat -c%s "${UEFI_FD}")
BOOTSHIM_SIZE=$(stat -c%s "${BOOTSHIM}")
log_info "UEFI FD size: ${UEFI_SIZE} bytes ($((UEFI_SIZE / 1024 / 1024)) MB)"
log_info "BootShim size: ${BOOTSHIM_SIZE} bytes"

# Patch BootShim: bytes 8:16 (text_offset = 0), 16:24 (image_size), 24:32 (flags = 0x0a)
log_info "Patching BootShim (text_offset=0, flags=0x0a)..."
EXTRA_SIZE=0
if [[ -f "/home/parrot/pixel6_hwinfo/test.sparse" ]]; then
    EXTRA_SIZE=$(stat -c%s "/home/parrot/pixel6_hwinfo/test.sparse")
fi
TOTAL_IMG_SIZE=$(( (UEFI_SIZE + BOOTSHIM_SIZE + EXTRA_SIZE + 0xFFFFF) & ~0xFFFFF ))
python3 << PYEOF
import struct
with open("${BOOTSHIM}", 'r+b') as f:
    # Read current BootShim
    data = bytearray(f.read())
    # text_offset at offset 8 (8 bytes) = 0
    data[8:16] = struct.pack('<Q', 0)
    # image_size at offset 16 (8 bytes)
    data[16:24] = struct.pack('<Q', ${TOTAL_IMG_SIZE})
    # flags at offset 24 (8 bytes) = 0x0a (LE, no compression)
    data[24:32] = struct.pack('<Q', 0x0a)
    # Verify ARM64 magic at offset 56
    assert data[56:60] == b'ARMd', f"Bad magic: {data[56:60]}"
    f.seek(0)
    f.write(data)
    f.truncate()
print(f"BootShim patched successfully (image_size=0x{${TOTAL_IMG_SIZE}:x})")
PYEOF

# Prepend BootShim to UEFI FD and append test.sparse if available
log_info "Prepending BootShim to UEFI FD..."
if [[ -f "/home/parrot/pixel6_hwinfo/test.sparse" ]]; then
    cat "${BOOTSHIM}" "${UEFI_FD}" "/home/parrot/pixel6_hwinfo/test.sparse" > "${WRAPPED_FD}"
    log_info "Appended /home/parrot/pixel6_hwinfo/test.sparse after UEFI FD"
else
    cat "${BOOTSHIM}" "${UEFI_FD}" > "${WRAPPED_FD}"
fi

WRAPPED_SIZE=$(stat -c%s "${WRAPPED_FD}")
log_info "Wrapped FD size: ${WRAPPED_SIZE} bytes ($((WRAPPED_SIZE / 1024 / 1024)) MB)"

# Verify wrapped FD header (BootShim + ARM64 magic)
log_info "Verifying wrapped FD header (xxd -l 128):"
xxd -l 128 "${WRAPPED_FD}"

# Create dummy ramdisk (4KB zeroed, LZ4 compressed)
log_info "Creating dummy ramdisk (4KB zeroed, LZ4 compressed)..."
dd if=/dev/zero bs=4096 count=1 2>/dev/null | lz4 -l -f - "${DUMMY_RAMDISK}"
DUMMY_SIZE=$(stat -c%s "${DUMMY_RAMDISK}")
log_info "Dummy ramdisk size: ${DUMMY_SIZE} bytes"
RAMDISK_IMG="${DUMMY_RAMDISK}"

# Compress wrapped FD with lz4 (legacy format, 4 MB chunks so no block exceeds 8 MB ABL limit)
log_info "Compressing wrapped FD with lz4 (legacy format, <=4 MB blocks)..."
python3 << PYEOF
import struct, subprocess

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB per block
LZ4_LEGACY_MAGIC = b'\x02\x21\x4c\x18'

with open("${WRAPPED_FD}", "rb") as fin, open("${COMPRESSED_KERNEL}", "wb") as fout:
    fout.write(LZ4_LEGACY_MAGIC)
    idx = 0
    while True:
        chunk = fin.read(CHUNK_SIZE)
        if not chunk:
            break
        p = subprocess.run(["lz4", "-l", "-f", "-", "-"], input=chunk, capture_output=True, check=True)
        out = p.stdout
        assert out[:4] == LZ4_LEGACY_MAGIC, f"Unexpected lz4 magic: {out[:4].hex()}"
        # Strip 4-byte legacy magic and write the block(s)
        fout.write(out[4:])
        blk_sz = struct.unpack("<I", out[4:8])[0]
        print(f"  LZ4 block {idx}: raw={len(chunk)} -> comp={blk_sz} (0x{blk_sz:x})")
        assert blk_sz < 0x800000, f"Block {idx} too large: {blk_sz}"
        idx += 1

# Verify round-trip decompression matches WRAPPED_FD exactly
p = subprocess.run(["lz4", "-d", "${COMPRESSED_KERNEL}", "-"], capture_output=True, check=True)
with open("${WRAPPED_FD}", "rb") as f:
    orig = f.read()
assert p.stdout == orig, f"Round-trip mismatch: {len(p.stdout)} != {len(orig)}"
print(f"LZ4 round-trip verification OK ({len(orig)} bytes)")
PYEOF

COMPRESSED_SIZE=$(stat -c%s "${COMPRESSED_KERNEL}")
log_info "Compressed size: ${COMPRESSED_SIZE} bytes ($((COMPRESSED_SIZE / 1024 / 1024)) MB)"

# Check size limit (ABL loads ~77MB max)
MAX_SIZE=$((77 * 1024 * 1024))
if [[ ${COMPRESSED_SIZE} -gt ${MAX_SIZE} ]]; then
    log_error "Compressed kernel too large: ${COMPRESSED_SIZE} > ${MAX_SIZE} (ABL limit)"
    exit 1
fi
log_info "Size check: OK (${COMPRESSED_SIZE} < ${MAX_SIZE})"

# Build boot image using mkbootimg with dummy ramdisk
log_info "Building boot.img with mkbootimg (v4, with dummy ramdisk)..."
mkbootimg \
    --kernel "${COMPRESSED_KERNEL}" \
    --ramdisk "${RAMDISK_IMG}" \
    --cmdline "${CMDLINE}" \
    --base "${BASE_ADDR}" \
    --kernel_offset "${KERNEL_OFFSET}" \
    --ramdisk_offset "${RAMDISK_OFFSET}" \
    --tags_offset "${TAGS_OFFSET}" \
    --os_version 17.0.0 \
    --os_patch_level 2026-07 \
    --board "${BOARD}" \
    --pagesize "${PAGE_SIZE}" \
    --header_version "${HEADER_VERSION}" \
    -o "${OUTPUT_IMG}"

# Append AVB hash footer (required for Pixel 6 ABL on fastboot boot)
# Use unsigned footer (no --key, no --algorithm)
log_info "Appending AVB hash footer (64 MB partition size)..."
avbtool add_hash_footer \
    --image "${OUTPUT_IMG}" \
    --partition_size 67108864 \
    --partition_name boot \
    --rollback_index 0

# Verify output
OUTPUT_SIZE=$(stat -c%s "${OUTPUT_IMG}")
log_info "Output image: ${OUTPUT_IMG} (${OUTPUT_SIZE} bytes, $((OUTPUT_SIZE / 1024 / 1024)) MB)"

# Quick sanity check
python3 << PYEOF
import struct
with open("${OUTPUT_IMG}", 'rb') as f:
    data = f.read()

# Check magic
assert data[:8] == b"ANDROID!", f"Bad magic: {data[:8]}"

# Check header version (v4 at offset 40 for boot_img_hdr_v4)
hv = struct.unpack('<I', data[40:44])[0]
print(f"Header version: {hv}")
assert hv == 4, f"Expected header_version 4, got {hv}"

# Check header size (at offset 20)
hs = struct.unpack('<I', data[20:24])[0]
print(f"Header size: {hs}")

# Check kernel size (at offset 8)
ks = struct.unpack('<I', data[8:12])[0]
print(f"Kernel size: {ks}")

# Check ramdisk size (at offset 12)
rs = struct.unpack('<I', data[12:16])[0]
print(f"Ramdisk size: {rs}")

# Check cmdline (at offset 68)
cmdline = data[68:580].rstrip(b'\x00')
print(f"Cmdline: {cmdline[:80]}")

# Check kernel magic (lz4 legacy at page_size offset)
kernel_offset = 4096
kernel_magic = data[kernel_offset:kernel_offset+4]
print(f"Kernel magic: {kernel_magic.hex()}")
if kernel_magic == b'\x02\x21\x4c\x18':
    print("Kernel is lz4 legacy compressed (correct for Android)")

# Check for AVB footer at end
footer = data[-64:]
if footer[:4] == b'AVB0' or footer[:4] == b'AVBf':
    print(f"AVB footer found: {footer[:4]}")
else:
    print(f"Warning: AVB footer not found at end: {footer[:4].hex()}")

print("Image verification: OK")
PYEOF

log_info "Done! Test with:"
log_info "  fastboot boot ${OUTPUT_IMG}"
echo
log_warn "NOTE: This boots UEFI to RAM only - no partitions are flashed."
log_warn "      You should see serial output on UART0 (115200 8N1)."
log_warn "      On-screen: DarwinBoot banner, then 5-second countdown to boot macOS."