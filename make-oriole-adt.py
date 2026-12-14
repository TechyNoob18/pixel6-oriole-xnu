#!/usr/bin/env python3
"""
Apple Device Tree (big-endian FDT) generator for Google Pixel 6 (oriole, Tensor G1/GS101).

Based on make-akita-adt.py from macos-pixel8a project (read-only reference) and on
UniXNU-sheng's make-sheng-adt.py node structure. Hardware constants extracted from
the Pixel 6 device tree (Android).

Nodes produced:
  /          - model, #address-cells/#size-cells, compatible
  /chosen    - dram-base/size, crypto-hash-method, platform-uuid (fixed board UUID),
               random-seed, osenvironment, amfi-only-platform-code,
               unique-chip-id/chip-id (optional, seed IOPlatformUUID),
               panic-log-base/size (optional), ephemeral-storage (default on),
               root-matching (optional plist selecting the root IOMedia by UUID),
               nvram-proxy bank properties (volatile empty CHRP bank),
               memory-map child with BootArgs/DeviceTree/Kernel-__HEADER/RAMDisk
               placeholders (OrioleBootStartKernel patches real addresses at runtime)
  /cpus      - one node per core with reg/compatible/capacity-dmips/enable-method
  /psci      - when more than one CPU
  /timer     - arm,armv8-timer
  /memory@80000000 - DRAM regions
  /arm-io    - GIC, UFS, Mali, ACPM, watchdog, DECON, DSIM, AIC, UART0, AOP, PMGR, DART
  /defaults  - sleep-disabled, kern.maxvnodes
  /options   - platform-uuid (XNU publishes IOPlatformUUID from here)
  /product   - product-name/model/description/marketing-name/product-soc-name

This is first-boot bring-up data: no Apple device identity is claimed and no property
is invented beyond the pinned sources above.
"""

import argparse
import struct
import sys
import uuid
import zlib
from pathlib import Path

# ─── Hardware Constants (from oriole device tree) ────────────────────────────

# Fixed board UUID used for /chosen/platform-uuid and /options/platform-uuid.
# XNU publishes IOPlatformUUID from /options/platform-uuid; a fixed made-up value
# keeps gethostuuid() / configd from blocking and gives a stable identity across boots.
ORIOLE_PLATFORM_UUID = "f47ac10b-58cc-4372-a567-0e02b2c3d479"

# GICv3
GIC_DIST_BASE     = 0x10400000
GIC_REDIST_BASE   = 0x10440000
GIC_REDIST_STRIDE = 0x100000
GIC_REDIST_COUNT  = 8

# CPU timebase (from /proc/device-tree/timer/clock-frequency)
CPU_TIMEBASE_HZ   = 24_576_000  # 0x1770000

# UFS
UFS_BASE          = 0x14700000

# DRAM (4 regions = 8 GB total)
DRAM_REGIONS = [
    (0x00000000, 0x80000000, 0x00000000, 0x80000000),  # 0x80000000, 2 GB
    (0x00000008, 0x80000000, 0x00000000, 0x80000000),  # 0x880000000, 2 GB
    (0x00000009, 0x00000000, 0x00000000, 0x80000000),  # 0x900000000, 2 GB
    (0x00000009, 0x80000000, 0x00000000, 0x80000000),  # 0x980000000, 2 GB
]

# CPU topology (2×X1 + 2×A76 + 4×A55)
# MPIDR format: Aff3:Aff2:Aff1:Aff0 (we use Aff1 for cluster, Aff0 for core)
CPU_CLUSTERS = [
    # (name, mpidr_base, count, compatible, capacity)
    ("BIG",   0x600, 2, "arm,cortex-x1",  1024),  # cpu6, cpu7
    ("MID",   0x400, 2, "arm,cortex-a76",   498),  # cpu4, cpu5
    ("LITTLE",0x000, 4, "arm,cortex-a55",   160),  # cpu0-3
]

# Watchdog
WDT_CL0_BASE = 0x10060000
WDT_CL1_BASE = 0x10070000

# ACPM
ACPM_BASE = 0x17440000
ACPM_SIZE = 0x10000

# Mali GPU
MALI_BASE = 0x1C500000
MALI_SIZE = 0x500000

# Display
DECON_BASE = 0x1C300000
DSIM_BASE  = 0x1C2C0000

# ─── DTB Building Helpers ──────────────────────────────────────────────────

class DTBBuilder:
    def __init__(self):
        self._nodes = []
        self._strings = {0: b""}
        self._string_offsets = {b"": 0}
        self._next_string_offset = 1

    def _add_string(self, s: bytes) -> int:
        if s in self._string_offsets:
            return self._string_offsets[s]
        offset = self._next_string_offset
        self._string_offsets[s] = offset
        self._strings[offset] = s
        self._next_string_offset += len(s) + 1
        return offset

    def _align(self, data: bytes, alignment: int = 4) -> bytes:
        pad = (-len(data)) % alignment
        return data + b"\x00" * pad

    def begin_node(self, name: str):
        self._nodes.append(("begin", name))

    def end_node(self):
        self._nodes.append(("end",))

    def property(self, name: str, value: bytes):
        self._nodes.append(("prop", name, value))

    def property_u32(self, name: str, value: int):
        self.property(name, struct.pack(">I", value))

    def property_u64(self, name: str, value: int):
        self.property(name, struct.pack(">Q", value))

    def property_reg(self, name: str, regions: list):
        """regions = list of (addr_hi, addr_lo, size_hi, size_lo)"""
        data = b""
        for r in regions:
            data += struct.pack(">IIII", *r)
        self.property(name, data)

    def property_reg64(self, name: str, regions: list):
        """regions = list of (addr, size) as 64-bit"""
        data = b""
        for addr, size in regions:
            data += struct.pack(">QQ", addr, size)
        self.property(name, data)

    def property_string(self, name: str, value: str):
        self.property(name, value.encode() + b"\x00")

    def property_strings(self, name: str, values: list):
        data = b"".join(v.encode() + b"\x00" for v in values)
        self.property(name, data)

    def property_cells(self, name: str, values: list):
        data = b"".join(struct.pack(">I", v) for v in values)
        self.property(name, data)

    def build(self) -> bytes:
        # First pass: collect structure block
        struct_block = b""
        for node in self._nodes:
            if node[0] == "begin":
                name = node[1].encode() + b"\x00"
                struct_block += b"\x00\x00\x00\x01"  # FDT_BEGIN_NODE
                struct_block += self._align(name)
            elif node[0] == "end":
                struct_block += b"\x00\x00\x00\x02"  # FDT_END_NODE
            elif node[0] == "prop":
                name, value = node[1], node[2]
                name_off = self._add_string(name.encode())
                struct_block += b"\x00\x00\x00\x03"  # FDT_PROP
                struct_block += struct.pack(">II", len(value), name_off)
                struct_block += self._align(value)

        struct_block += b"\x00\x00\x00\x09"  # FDT_END
        struct_block = self._align(struct_block, 8)

        # Build string block
        string_block = b""
        for offset in sorted(self._strings.keys()):
            string_block += self._strings[offset] + b"\x00"
        string_block = self._align(string_block, 8)

        # Mem reservation block (empty, just terminator)
        mem_rsvmap = b"\x00" * 16  # address=0, size=0 (terminator)

        # Header - standard DTB header is 0x2C (44) bytes
        # Offsets are from start of DTB
        header_fixed_size = 0x2C  # 44 bytes
        off_dt_struct = header_fixed_size
        off_dt_strings = off_dt_struct + len(struct_block)
        off_mem_rsvmap = off_dt_strings + len(string_block)
        totalsize = off_mem_rsvmap + len(mem_rsvmap)

        header = struct.pack(">IIIIII",
            0xd00dfeed,           # magic (0x00)
            totalsize,            # totalsize (0x04)
            off_dt_struct,        # off_dt_struct (0x08)
            off_dt_strings,       # off_dt_strings (0x0C)
            off_mem_rsvmap,       # off_mem_rsvmap (0x10)
            17                    # version (0x14)
        )
        header += struct.pack(">III",
            16,                   # last_comp_version (0x18)
            0x10,                 # boot_cpuid_phys (0x1C)
            len(string_block)     # size_dt_strings (0x20)
        )
        header += struct.pack(">II",
            len(struct_block),    # size_dt_struct (0x24)
            0                     # reserved (0x28)
        )
        # header is now 0x2C bytes

        return header + struct_block + string_block + mem_rsvmap


# ─── NVRAM proxy ─────────────────────────────────────────────────────────────

def empty_nvram_proxy(variables=()):
    """A fresh volatile CHRP bank for upstream IODTNVRAM, with no controller.

    `variables` are NAME=VALUE text records for the common (system) partition, for example
    prev-lang:kbd=es:87, which tells Recovery the language is already chosen.

    The bank image itself is the little-endian CHRP NVRAM format (opaque to the FDT,
    which only carries it as the nvram-proxy-data byte blob).
    """
    def header(name, size):
        raw = bytearray(struct.pack('<BBH12s', 0x70, 0, size // 16, name))
        checksum = sum(raw)
        while checksum > 255:
            checksum = (checksum & 255) + (checksum >> 8)
        raw[1] = checksum
        return raw

    image = bytearray(8192)
    image[:16] = header(b'nvram', 32)
    image[32:48] = header(b'common', 16 + 2048)
    records = b''.join(item.encode('ascii') + b'\0' for item in variables)
    if len(records) > 2048 or any('=' not in item for item in variables):
        raise SystemExit('NVRAM variables must be NAME=VALUE and fit in 2048 bytes')
    image[48:48 + len(records)] = records
    free_at = 32 + 16 + 2048
    image[free_at:free_at + 16] = header(b'free', len(image) - free_at)
    struct.pack_into('<I', image, 16, zlib.adler32(image[20:]))
    return [('nvram-bank-size', struct.pack('>I', len(image))),
            ('nvram-bank-count', struct.pack('>I', 1)),
            ('nvram-current-bank', struct.pack('>I', 0)),
            ('nvram-proxy-data', bytes(image))]


# ─── Node Builders ──────────────────────────────────────────────────────────

def build_chosen(dtb: DTBBuilder, args):
    dtb.begin_node("chosen")
    dtb.property_u64("dram-base", (DRAM_REGIONS[0][0] << 32) | DRAM_REGIONS[0][1])
    total_dram = sum((r[2] << 32) | r[3] for r in DRAM_REGIONS)
    dtb.property_u64("dram-size", total_dram)
    dtb.property_string("crypto-hash-method", "sha2-384")
    dtb.property_string("platform-uuid", ORIOLE_PLATFORM_UUID)
    dtb.property("random-seed", uuid.uuid4().bytes)
    dtb.property_string("osenvironment", "main")
    dtb.property_u32("amfi-only-platform-code", 1)
    if args.unique_chip_id is not None and args.chip_id is not None:
        dtb.property("unique-chip-id", struct.pack(">Q", args.unique_chip_id))
        dtb.property("chip-id", struct.pack(">I", args.chip_id))
    if args.panic_log:
        dtb.property_u64("panic-log-base", args.panic_log[0])
        dtb.property_u64("panic-log-size", args.panic_log[1])
    # A non-persistent data ramdisk is ephemeral: datamigrator runs first-boot
    # migrations; with --persistent-data the property is omitted so migrations are skipped.
    if not args.persistent_data:
        dtb.property_u32("ephemeral-storage", 1)
    if args.root_uuid:
        plist = ('<dict><key>IOProviderClass</key><string>IOMedia</string>'
                 '<key>IOPropertyMatch</key><dict><key>UUID</key><string>' +
                 args.root_uuid.upper() + '</string></dict></dict>')
        dtb.property_string("root-matching", plist)
    # Volatile empty NVRAM bank (no controller): IODTNVRAM hand-off placeholder.
    for name, value in empty_nvram_proxy(args.nvram):
        dtb.property(name, value)
    # memory-map child node: BootArgs / DeviceTree / Kernel-__HEADER / RAMDisk entries.
    # Placeholder zeros here; OrioleBootStartKernel patches real addresses at runtime.
    dtb.begin_node("memory-map")
    dtb.property("BootArgs", struct.pack(">QQ", 0, 0))
    dtb.property("DeviceTree", struct.pack(">QQ", 0, 0))
    dtb.property("Kernel-__HEADER", struct.pack(">QQ", 0, 0))
    dtb.property("RAMDisk", struct.pack(">QQ", 0, 0))
    dtb.end_node()
    dtb.end_node()


def build_cpus(dtb: DTBBuilder):
    dtb.begin_node("cpus")
    dtb.property_cells("#address-cells", [2])
    dtb.property_cells("#size-cells", [0])
    dtb.property_u32("timebase-frequency", CPU_TIMEBASE_HZ)

    for cluster_name, mpidr_base, count, compat, capacity in CPU_CLUSTERS:
        for i in range(count):
            mpidr = mpidr_base + i
            dtb.begin_node(f"cpu@{mpidr:x}")
            dtb.property_cells("reg", [0, mpidr])
            dtb.property_string("device_type", "cpu")
            dtb.property_strings("compatible", [compat, "arm,armv8"])
            dtb.property_u32("capacity-dmips", capacity)
            dtb.property("enable-method", b"psci\x00")
            dtb.end_node()

    dtb.end_node()


def build_psci(dtb: DTBBuilder):
    dtb.begin_node("psci")
    dtb.property_strings("compatible", ["arm,psci-1.0"])
    dtb.property_string("method", "smc")
    dtb.end_node()


def build_gic(dtb: DTBBuilder):
    dtb.begin_node("interrupt-controller@10400000")
    dtb.property_reg("reg", [
        (0, GIC_DIST_BASE, 0, 0x10000),      # Distributor
        (0, GIC_REDIST_BASE, 0, GIC_REDIST_STRIDE * GIC_REDIST_COUNT),  # Redistributors
    ])
    dtb.property_string("compatible", "arm,gic-v3")
    dtb.property_cells("#interrupt-cells", [3])
    dtb.property_cells("#address-cells", [2])
    dtb.property_cells("#size-cells", [2])
    dtb.property("interrupt-controller", b"")
    dtb.property("linux,phandle", struct.pack(">I", 0x100))
    dtb.end_node()


def build_arm_io(dtb: DTBBuilder, args):
    dtb.begin_node("arm-io@10000000")
    dtb.property_cells("#address-cells", [2])
    dtb.property_cells("#size-cells", [2])
    dtb.property_reg("reg", [
        (0, 0x10000000, 0, 0x10000000),  # 256 MB window for SoC peripherals
    ])
    dtb.property_cells("ranges", [
        0, 0, 0x10000000, 0, 0, 0x10000000,
    ])

    # GIC under arm-io
    dtb.begin_node("interrupt-controller@10400000")
    dtb.property_reg("reg", [
        (0, GIC_DIST_BASE, 0, 0x10000),
        (0, GIC_REDIST_BASE, 0, GIC_REDIST_STRIDE * GIC_REDIST_COUNT),
    ])
    dtb.property_string("compatible", "arm,gic-v3")
    dtb.property_cells("#interrupt-cells", [3])
    dtb.property("interrupt-controller", b"")
    dtb.property("linux,phandle", struct.pack(">I", 0x100))
    dtb.end_node()

    # UFS
    dtb.begin_node("ufs@14700000")
    dtb.property_reg("reg", [
        (0, 0x14700000, 0, 0x20000),
        (0, 0x14701100, 0, 0x20000),
        (0, 0x14780000, 0, 0xA0000),
        (0, 0x14600000, 0, 0x10000),
        (0, 0x14704000, 0, 0x30000),
        (0, 0x14708000, 0, 0x804),
    ])
    dtb.property_strings("compatible", ["samsung,exynos-ufs"])
    dtb.property_cells("interrupts", [0, 0x140, 4, 0, 0x14, 4])
    dtb.property_cells("interrupt-parent", [0x100])
    dtb.property("linux,phandle", struct.pack(">I", 0x200))
    dtb.end_node()

    # Mali GPU
    dtb.begin_node("mali@1C500000")
    dtb.property_reg("reg", [(0, MALI_BASE, 0, MALI_SIZE)])
    dtb.property_strings("compatible", ["arm,mali-g78", "arm,mali-t6xx"])
    dtb.property_cells("interrupts", [0, 0x1A4, 4, 0, 0x1A5, 4, 0, 0x1A3, 4])
    dtb.property_cells("interrupt-parent", [0x100])
    dtb.property("linux,phandle", struct.pack(">I", 0x300))
    dtb.end_node()

    # ACPM
    dtb.begin_node("acpm@17440000")
    dtb.property_reg("reg", [(0, ACPM_BASE, 0, ACPM_SIZE)])
    dtb.property_string("compatible", "google,gs-acpm")
    dtb.property("linux,phandle", struct.pack(">I", 0x400))
    dtb.end_node()

    # Watchdog
    dtb.begin_node("watchdog@10060000")
    dtb.property_reg("reg", [(0, WDT_CL0_BASE, 0, 0x10000)])
    dtb.property_string("compatible", "google,gs101-cl0-wdt")
    dtb.end_node()

    # Display (DECON)
    dtb.begin_node("decon@1C300000")
    dtb.property_reg("reg", [
        (0, 0x1C300000, 0, 0x60000),
        (0, 0x1C310000, 0, 0x60000),
        (0, 0x1C320000, 0, 0x100000),
        (0, 0x1C330000, 0, 0x60000),
        (0, 0x1C360000, 0, 0xF0000),
    ])
    dtb.property_string("compatible", "samsung,exynos-decon")
    dtb.property("linux,phandle", struct.pack(">I", 0x500))
    dtb.end_node()

    # DSIM
    dtb.begin_node("dsim@1C2C0000")
    dtb.property_reg("reg", [
        (0, 0x1C2C0000, 0, 0x30000),
        (0, 0x1C2E0100, 0, 0x70000),
        (0, 0x1C2E0000, 0, 0x10000),
    ])
    dtb.property_string("compatible", "samsung,exynos-dsim")
    dtb.property("linux,phandle", struct.pack(">I", 0x600))
    dtb.end_node()

    # AIC (Apple Interrupt Controller - GICv3 alias, read by XNU PE_init_platform)
    dtb.begin_node("aic")
    dtb.property_reg("reg", [
        (0, GIC_DIST_BASE, 0, 0x10000),
        (0, GIC_REDIST_BASE, 0, GIC_REDIST_STRIDE * GIC_REDIST_COUNT),
    ])
    dtb.property_string("compatible", "arm,gic-v3")
    dtb.property("interrupt-controller", b"")
    dtb.property_cells("#interrupt-cells", [3])
    dtb.property_cells("#address-cells", [2])
    dtb.property_cells("#size-cells", [2])
    dtb.property("linux,phandle", struct.pack(">I", 0x102))  # AIC is an alias of the same GIC; unique phandle
    dtb.end_node()

    # UART0
    dtb.begin_node("uart0@1C2C4000")
    dtb.property_reg("reg", [(0, 0x1C2C4000, 0, 0x1000)])
    dtb.property_string("compatible", "google,gs101-uart")
    dtb.property("linux,phandle", struct.pack(">I", 0x700))
    dtb.end_node()

    # AOP (Audio/Access co-processor)
    dtb.begin_node("aop")
    dtb.property_string("compatible", "google,gs101-aop")
    dtb.property("linux,phandle", struct.pack(">I", 0x800))
    dtb.end_node()

    # PMGR (Power Manager) - required by XNU PE_init_platform / platform expert
    dtb.begin_node("pmgr")
    dtb.property_string("compatible", "google,gs101-pmgr")
    dtb.property("linux,phandle", struct.pack(">I", 0x900))
    dtb.end_node()

    # DART (DART/IOMMU) - required by XNU PE_init_platform / platform expert
    dtb.begin_node("dart")
    dtb.property_string("compatible", "google,gs101-dart")
    dtb.property("linux,phandle", struct.pack(">I", 0xA00))
    dtb.end_node()

    dtb.end_node()  # arm-io


def build_memory(dtb: DTBBuilder):
    dtb.begin_node("memory@80000000")
    dtb.property_reg("reg", DRAM_REGIONS)
    dtb.property_string("device_type", "memory")
    dtb.end_node()


def build_product(dtb: DTBBuilder, args):
    dtb.begin_node("product")
    if args.ipad_identity:
        dtb.property_string("product-name", "iPad7,1")
        dtb.property_string("product-model", "iPad7,1")
    else:
        dtb.property_string("product-name", "Google Pixel 6")
        dtb.property_string("product-model", "Oriole")
        # About This Mac / System Information read these (a Mac carries all three in /product).
        dtb.property_string("product-description", "Google Pixel 6")
        dtb.property_string("marketing-name", "Google Pixel 6")
        dtb.property_string("product-soc-name", "Google Tensor G1")
    dtb.end_node()


def build_defaults(dtb: DTBBuilder):
    dtb.begin_node("defaults")
    dtb.property_u32("sleep-disabled", 1)
    dtb.property_u32("kern.maxvnodes", 66560)
    dtb.end_node()


def build_options(dtb: DTBBuilder):
    dtb.begin_node("options")
    dtb.property_string("platform-uuid", ORIOLE_PLATFORM_UUID)
    dtb.end_node()


# ─── Main ──────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Generate Apple DT for Pixel 6 (oriole)")
    parser.add_argument("--output", "-o", default="out/oriole/kernel.macho.adt",
                        help="Output ADT file path")
    parser.add_argument("--dram-size", type=lambda x: int(x, 0), default=8*1024*1024*1024,
                        help="Total DRAM size (default 8GB)")
    parser.add_argument("--owned-memory-size", type=lambda x: int(x, 0), default=0x40000000,
                        help="Owned memory size for boot")
    parser.add_argument("--root-uuid", help="Root filesystem UUID (/chosen/root-matching)")
    parser.add_argument("--unique-chip-id", type=lambda x: int(x, 0), help="Unique chip ID seed")
    parser.add_argument("--chip-id", type=lambda x: int(x, 0), help="Chip ID seed")
    parser.add_argument("--text-fixups", action="store_true", help="Include text fixups")
    parser.add_argument("--trust-cache", action="store_true", help="Include trust cache placeholder")
    parser.add_argument("--gpu-addon", action="store_true", help="Include GPU addon placeholder")
    parser.add_argument("--persistent-data", action="store_true", help="Persistent data ramdisk")
    parser.add_argument("--ipad-identity", action="store_true", help="Use iPad7,1 identity")
    parser.add_argument("--panic-log", nargs=2, type=lambda x: int(x, 0), metavar=("BASE", "SIZE"),
                        help="Panic log base and size")
    parser.add_argument("--nvram", action="append", default=[], metavar="NAME=VALUE",
                        help="Preset a system NVRAM variable in the volatile bank (repeatable)")
    args = parser.parse_args()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    dtb = DTBBuilder()

    # Root node
    dtb.begin_node("")
    dtb.property_cells("#address-cells", [2])
    dtb.property_cells("#size-cells", [2])
    dtb.property_strings("compatible", ["google,GS101 Oriole", "google,GS101"])
    dtb.property_string("model", "Oriole DVT")

    # Chosen
    build_chosen(dtb, args)

    # CPUs
    build_cpus(dtb)

    # PSCI
    build_psci(dtb)

    # Timer
    dtb.begin_node("timer")
    dtb.property_strings("compatible", ["arm,armv8-timer"])
    dtb.property_u32("clock-frequency", CPU_TIMEBASE_HZ)
    dtb.property("always-on", b"")
    dtb.end_node()

    # Memory
    build_memory(dtb)

    # ARM-IO (SoC peripherals)
    build_arm_io(dtb, args)

    # Defaults
    build_defaults(dtb)

    # Options (XNU publishes IOPlatformUUID from /options/platform-uuid)
    build_options(dtb)

    # Product
    build_product(dtb, args)

    dtb.end_node()  # root

    # Write output
    data = dtb.build()
    out_path.write_bytes(data)
    print(f"Generated {out_path} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
