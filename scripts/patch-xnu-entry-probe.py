#!/usr/bin/env python3
"""Put boot-progress probes into a COPY of the source XNU kernel (never the original).

There is no serial console on the device and the kernel cannot draw before its
own video console exists, so the early boot stages are reported by side
channels. The stage code lives in the zero padding after the kernel entry
(_start is one `b`) and displaced instructions are re-executed there:

  stage 1 (kernel entry, MMU off)       blue bar, then continues
  stage 2 (just before the MMU is on)   magenta bar, then continues
  stage 3 (right after the MMU is on)   waits --reset-delay seconds, then PSCI
                                        SYSTEM_RESET. A reboot by itself after
                                        that time shows the CPU got through the
                                        MMU enable; the frame buffer is not
                                        mapped by then, so time is the signal.
  panic screen (--panic-screen)         panic() and its common panic funnel draw
                                        their format string on the
                                        kernel's own frame buffer mapping and
                                        stops (scripts/xnu-panic-screen.c).
                                        --no-reset leaves out stages 3 and 4.
  --panic-record BASE:SIZE              also copy the message into that physical
                                        range (the board's panic_log) and mark it
                                        complete, so firmware can read it back on
                                        the next boot.  This is the channel for a
                                        kernel that panics before its own panic
                                        log is mapped.
  stage 4 (--reset-after SYMBOL)        the same wait and reset, but placed after
                                        the call to SYMBOL in --in FUNCTION (the
                                        Nth call, --occurrence). It replaces
                                        stage 3, so one run asks one question:
                                        did the kernel get past that call?

The bars are the 1/16th bands of the frame buffer below the green one that
DarwinBoot paints (band index = stage). Each patch site is checked against its
expected original instruction first, and the tool refuses a kernel that does
not match. Offsets are specific to the kernel built by build-xnu-4k-baseline.sh.
"""
import argparse
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from unixnu.util import tool

ENTRY_VA = 0xFFFFFFF00B9D0488        # LC_UNIXTHREAD pc, `b start_first_cpu`
START_FIRST_CPU = 0xFFFFFFF00B9D205C
MMU_ENABLE_VA = 0xFFFFFFF00B9D2330   # msr SCTLR_EL1, x0
AFTER_MMU_VA = 0xFFFFFFF00B9D2350    # mov x0, #0x300000
PANIC_VA = 0xFFFFFFF00BF69B04      # _panic
VINFO_VA = 0xFFFFFFF00C0A2970      # _vinfo
PANIC_RECORD = None                # (base, size) when --panic-record is given
# The stage 4 record: hit counter, the counter's value when it was taken, and
# w0 after the call, closed by RECORD_END, in whatever DRAM is already declared
# for reading back (board.toml [payload.adt] panic_record).
RECORD_BASE = 0xb0800000
RECORD_END = 0x534634              # "4FS"
PANIC_CAVE_END = 0xFFFFFFF00B9D0FF0
CAVE_SIZE = 0x60
CAVES = {1: 0xFFFFFFF00B9D0500, 2: 0xFFFFFFF00B9D0560, 3: 0xFFFFFFF00B9D05C0, 4: 0xFFFFFFF00B9D0620,
         5: 0xFFFFFFF00B9D0680}
# Stage 4 is one branch from the call site, and the displaced `bl callee` is
# more than CAVE_SIZE has room for, so it gets two caves: the call site goes to
# cave 4 (call, then a branch to cave 5) and cave 5 waits and resets.
VALIDATE_CAVE = 5
TIMEBASE = 19200000

# 24x24 px status square in the bottom-right corner (12px gap, 24px edge margin):
# slot 0 (DarwinBoot green) at x=width-120, slot 1 (blue) at x=width-84, slot 2 (magenta) at x=width-48, y=height-48.
# Fits in 22 insns (stage 1 = 92 B, stage 2 = 96 B == CAVE_SIZE) and clobbers only x1-x4, w6.
PAINT = """
  ldr x1, [{args}, #0x28]
  cbz x1, 2f
  ldr x2, [{args}, #0x38]
  ldr x3, [{args}, #0x40]
  ldr x4, [{args}, #0x48]
  subs x3, x3, #{xoff}
  b.lo 2f
  subs x4, x4, #48
  b.lo 2f
  madd x1, x4, x2, x1
  add x1, x1, x3, lsl #2
  movz w6, #{lo}
  movk w6, #{hi}, lsl #16
  mov x4, #24
1:
  mov x3, #96
3:
  subs x3, x3, #4
  str w6, [x1, x3]
  b.ne 3b
  add x1, x1, x2
  subs x4, x4, #1
  b.ne 1b
  dsb sy
2:
"""

SOURCES = {
    # Milestone 0: fill the whole panel green and never return.  Green is used
    # because the relay firmware only ever paints red/blue; a solid green screen
    # is unmistakably the kernel.  {args} is the register that holds the boot
    # args at the chosen checkpoint (x0 at entry, x20 once _start_first_cpu has
    # saved them).
    'F': """.text
.global _start
_start:
  ldr x1, [{args}, #0x28]
  cbz x1, 2f
  ldr x2, [{args}, #0x38]
  ldr x3, [{args}, #0x40]
  ldr x4, [{args}, #0x48]
  movz w6, #0xFF00
  movk w6, #0xFF00, lsl #16
1:
  mov x5, x3
  mov x7, x1
3:
  str w6, [x7], #4
  subs x5, x5, #1
  b.ne 3b
  add x1, x1, x2
  subs x4, x4, #1
  b.ne 1b
2:
  wfe
  b 2b
""",
    # Reachability ladder: replace the first instruction of a symbol with a
    # permanent wfe loop.  The phone freezes instead of resetting when, and only
    # when, control actually arrives there.
    'H': """.text
.global _start
_start:
  wfe
  b _start
""",
    1: ".text\n.global _start\n_start:\n" + PAINT.format(args='x0', xoff=84, lo='0x00FF', hi='0xFF00') + "  b target\n",
    2: ".text\n.global _start\n_start:\n" + PAINT.format(args='x20', xoff=48, lo='0x00FF', hi='0xFFFF')
       + "  msr SCTLR_EL1, x0\n  b target\n",
    3: """.text
.global _start
_start:
  mov x0, #0x300000
  mrs x1, cntpct_el0
  ldr x2, ={ticks}
  add x2, x1, x2
1:
  isb
  mrs x1, cntpct_el0
  cmp x1, x2
  b.lo 1b
  movz w0, #0x0009
  movk w0, #0x8400, lsl #16
  mov x1, xzr
  mov x2, xzr
  mov x3, xzr
  smc #0
2:
  wfe
  b 2b
""" + ".ltorg\n",
    4: """.text
.global _start
_start:
  bl callee
  mov x9, x0
{record_setup}
  ldr w3, [x2]
  add w3, w3, #1
  stlr w3, [x2]
  mrs x1, cntpct_el0
  str w1, [x2, #4]
  str w9, [x2, #8]
  mov w0, #{end_lo}
  movk w0, #{end_hi}, lsl 16
  str w0, [x2, #12]
9:
  b next
""" + ".ltorg\n",
    # Stage 4 without the record write: call, then fall straight into cave 5.
    # Used to tell "the call returned" (cave 5 waits and resets) from "the call
    # hung or faulted" (instant reset) without touching any memory.
    '4n': """.text
.global _start
_start:
  bl callee
9:
  b next
""" + ".ltorg\n",
    # Cave 5 of stage 4: the same wait and reset as stage 3, so the record does
    # not have to be trusted with "did the probe run, and how many times": the
    # hit count and the counter it was taken at are in the range the firmware
    # reads back.
    5: """.text
.global _start
_start:
  mov x0, #{delay_s}
  mrs x1, cntpct_el0
  ldr x2, ={ticks}
  add x2, x1, x2
1:
  isb
  mrs x1, cntpct_el0
  cmp x1, x2
  b.lo 1b
  movz w0, #0x0009
  movk w0, #0x8400, lsl #16
  mov x1, xzr
  mov x2, xzr
  mov x3, xzr
  smc #0
2:
  wfe
  b 2b
""" + ".ltorg\n",
}

RESET_BEFORE = """.text
.global _start
_start:
  movz w0, #0x0009
  movk w0, #0x8400, lsl #16
  mov x1, xzr
  mov x2, xzr
  mov x3, xzr
  smc #0
1:
  wfe
  b 1b
"""


def kernel_symbols(kernel):
    """Address -> name for the kernel's symbols, from llvm-nm."""
    nm = tool('llvm-nm')
    table = {}
    for line in subprocess.run([nm, '-n', kernel], capture_output=True, text=True, check=True).stdout.splitlines():
        parts = line.split()
        if len(parts) == 3:
            try:
                address = int(parts[0], 16)
            except ValueError:
                continue
            table.setdefault(address, parts[2])
    return table


def function_range(symbols, name):
    """Start and end (next symbol) of a function by its symbol name."""
    starts = sorted(symbols)
    for start, symbol in symbols.items():
        if symbol == name:
            return start, next(address for address in starts if address > start)
    raise SystemExit(f'No symbol {name} in the kernel')


def find_call(data, symbols, function, name, occurrence):
    """The VA and target of the Nth `bl name` inside FUNCTION."""
    hits = []
    low, high = function_range(symbols, function)
    for va in range(low, high, 4):
        word = struct.unpack_from('<I', data, file_offset(va))[0]
        if word >> 26 == 0b100101:
            delta = word & 0x3FFFFFF
            delta -= (1 << 26) if delta & (1 << 25) else 0
            target = va + delta * 4
            if symbols.get(target) == name:
                hits.append((va, target))
    if len(hits) < occurrence:
        raise SystemExit(f'{function} has {len(hits)} call(s) to {name}, not {occurrence}')
    return hits[occurrence - 1]


def assemble_c(source, va, workdir, symbols):
    """Build a freestanding C file for VA; returns (bytes, load address of the first byte, address of panic_screen).

    The linker may start .text a little after VA (it keeps the ELF headers in front), so the
    load address is read back from the ELF and is what the caller must write the bytes to."""
    clang = tool('clang')
    lld = tool('ld.lld')
    objcopy = tool('llvm-objcopy')
    nm = tool('llvm-nm')
    # UNIXNU_UEFI is the Mu-Silicium checkout when the unixnu driver runs this script.
    font_dir = Path(os.environ.get('UNIXNU_UEFI') or ROOT / 'uefi-sheng') / 'Silicon/Silicium/SiliciumPkg/Library/FrameBufferSerialPortLib'
    if not (font_dir / 'Font.h').is_file():
        raise SystemExit('Panic screen requires Mu-Silicium FrameBufferSerialPortLib/Font.h; '
                         'set --uefi PATH or [build] uefi in unixnu.local.toml '
                         '(UNIXNU_UEFI for direct script calls)')
    obj, elf, binary = (workdir / name for name in ('panic.o', 'panic.elf', 'panic.bin'))
    definitions = []
    for macro, name, width in (('MAX_MEM', '_max_mem', 8),
                               ('PAGE_TOTAL', '_vm_page_pages', 4),
                               ('PAGE_FREE', '_vm_page_free_count', 4)):
        address = symbols.get(name)
        if address is None or address % width or not any(
                base <= address and address + width <= base + size
                for base, size, _, _ in SEGMENTS):
            raise SystemExit(f'Missing or invalid diagnostic symbol {name}')
        definitions.append(f'-D{macro}={address:#x}UL')
    # Optional: the board's banner buffer for the panic message (kits/sheng/BootProgress.c); kernels without it get 0 (no copy).
    text = symbols.get('_boot_progress_panic_text')
    if text is not None:
        if not any(base <= text and text + 256 <= base + size for base, size, _, _ in SEGMENTS):
            raise SystemExit('Invalid _boot_progress_panic_text')
        definitions.append(f'-DPANIC_TEXT={text:#x}UL')
    if PANIC_RECORD:
        # The board's panic_log range: the message also goes there, because a kernel that
        # panics before its own panic log is mapped can only be read back by the firmware.
        # The code reaches the range through the kernel's physmap when the bootstrap V=P
        # table is already gone, so hand it the address of physmap_base as well.
        base, size = PANIC_RECORD
        if '_physmap_base' in symbols:
            definitions.append(f'-DPHYSMAP_SYM={symbols["_physmap_base"]:#x}UL')
        if '_panic_text_len' in symbols:
            definitions.append(f'-DPANIC_SLOT={symbols["_panic_text_len"] & ~0xfff:#x}UL')
        definitions.append(f'-DPANIC_RECORD_BASE={base:#x}UL')
        definitions.append(f'-DPANIC_RECORD_SIZE={size:#x}UL')
    subprocess.run([clang, '--target=aarch64-none-elf', '-ffreestanding', '-fno-builtin', '-fno-stack-protector',
                    '-mgeneral-regs-only', '-fno-pic', '-mcmodel=tiny', '-Oz', f'-DVINFO={VINFO_VA:#x}UL',
                    *definitions, f'-I{font_dir}', '-c', source, '-o', obj], check=True)
    script = workdir / 'panic.ld'
    script.write_text('SECTIONS { . = %#x; .text : { *(.text.a_entry) *(.text.a_common) *(.text*) *(.rodata*) } /DISCARD/ : { *(.comment) *(.note*) *(.eh_frame*) *(.ARM.*) } }\n' % va)
    size = tool('llvm-size')
    sizes = subprocess.run([size, '--format=berkeley', obj], capture_output=True, text=True, check=True).stdout.splitlines()[-1].split()
    if int(sizes[1]) or int(sizes[2]):
        # The code runs from the kernel's read-only text: a global would fault on its first store.
        raise SystemExit(f'{source.name} has writable data (data {sizes[1]}, bss {sizes[2]}); use the stack')
    subprocess.run([lld, '-T', script, '-e', 'panic_screen', obj, '-o', elf], check=True)
    # Only .text: a plain binary dump would start at the ELF headers kept in front of it.
    subprocess.run([objcopy, '-O', 'binary', '-j', '.text', elf, binary], check=True)
    readelf = tool('llvm-readelf')
    load = None
    for line in subprocess.run([readelf, '-S', elf], capture_output=True, text=True, check=True).stdout.splitlines():
        parts = line.replace('[', ' ').replace(']', ' ').split()
        if len(parts) >= 4 and parts[1] == '.text':
            load = int(parts[3], 16)
    if load is None or load < va:
        raise SystemExit('Cannot find where the linker put .text')
    entry = None
    for line in subprocess.run([nm, elf], capture_output=True, text=True, check=True).stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] == 'panic_screen':
            entry = int(parts[0], 16)
    if entry != load:
        raise SystemExit(f'panic_screen at {entry:#x} is not the first byte {load:#x}')
    return binary.read_bytes(), load, entry


def panic_common_entry(workdir, code, load):
    """Resolve the real alternate entry and verify its distinct argument ABI."""
    nm = tool('llvm-nm')
    names = {parts[2]: int(parts[0], 16)
             for line in subprocess.check_output([nm, workdir / 'panic.elf'], text=True).splitlines()
             if len(parts := line.split()) == 3}
    entry = names.get('panic_screen_common')
    main = names.get('panic_screen_main')
    if entry is None or main is None or not load <= entry <= load + len(code) - 8:
        raise SystemExit('Common panic renderer entry is missing or out of bounds')
    at = entry - load
    if code[at:at + 8] != struct.pack('<II', 0xf9400021, branch(entry + 4, main)):
        raise SystemExit('Common panic entry does not dereference the Darwin va_list pointer and branch to the renderer')
    return entry


ROOT = Path(__file__).resolve().parents[1]


SEGMENTS = []   # (vmaddr, vmsize, fileoff, filesize) of the kernel being patched


def load_segments(data):
    """Read the Mach-O segment table; the file layout differs between kernel builds."""
    magic, _, _, _, ncmds = struct.unpack_from('<IiiII', data, 0)
    if magic != 0xFEEDFACF:
        raise SystemExit('Not a 64-bit Mach-O')
    offset = 32
    SEGMENTS.clear()
    for _ in range(ncmds):
        cmd, size = struct.unpack_from('<II', data, offset)
        if cmd == 0x19:
            _, vmaddr, vmsize, fileoff, filesize = struct.unpack_from('<16sQQQQ', data, offset + 8)
            if filesize:
                SEGMENTS.append((vmaddr, vmsize, fileoff, filesize))
        offset += size


def unixthread_pc(data):
    """LC_UNIXTHREAD entry pc (arm64 thread state: flavor, count, x0..x28, fp, lr, sp, pc)."""
    offset = 32
    for _ in range(struct.unpack_from('<I', data, 16)[0]):
        cmd, size = struct.unpack_from('<II', data, offset)
        if cmd == 0x5:
            return struct.unpack_from('<Q', data, offset + 16 + 32 * 8)[0]
        offset += size
    raise SystemExit('No LC_UNIXTHREAD in kernel')


def rebase(kernel, data):
    """The probe sites are fixed offsets from the entry; shift them for another kernel build.

    _panic and _vinfo come from the symbol table when the kernel has one (the plain source
    kernel does); the retained candidate layout is the unshifted case.
    """
    global ENTRY_VA, START_FIRST_CPU, MMU_ENABLE_VA, AFTER_MMU_VA, PANIC_VA, VINFO_VA, PANIC_CAVE_END, CAVES
    delta = unixthread_pc(data) - ENTRY_VA
    if delta:
        ENTRY_VA += delta
        START_FIRST_CPU += delta
        MMU_ENABLE_VA += delta
        AFTER_MMU_VA += delta
        PANIC_CAVE_END += delta
        CAVES = {stage: va + delta for stage, va in CAVES.items()}
        PANIC_VA += delta
        VINFO_VA += delta
    names = {name: va for va, name in kernel_symbols(kernel).items()}
    if '_start_first_cpu' in names:
        START_FIRST_CPU = names['_start_first_cpu']
        # Native bootstrap table-capacity checks can grow before SCTLR setup.
        # Locate the unique instruction sequence in this bounded entry body;
        # do not assume a constant offset from the Mach-O entry point.
        matches = []
        for va in range(START_FIRST_CPU, START_FIRST_CPU + 0x1000, 4):
            def instruction(at):
                return struct.unpack_from('<I', data, file_offset(at))[0]
            if (instruction(va) == 0xD5181000 and
                    instruction(va + 4) == 0xD5033FDF and
                    instruction(va + 0x20) == 0xD2A00600 and
                    instruction(va + 0x24) == 0xD5181040):
                matches.append(va)
        if len(matches) != 1:
            raise SystemExit('Require one verified SCTLR/ISB/CPACR entry sequence')
        MMU_ENABLE_VA = matches[0]
        AFTER_MMU_VA = MMU_ENABLE_VA + 0x20
    if '_panic' in names and '_vinfo' in names:
        PANIC_VA = names['_panic']
        # Board diagnostics seed this ABI-compatible prefix from valid console
        # mappings, then pin it to their retained GOP mapping. Ordinary source
        # kernels without the observer retain the original vinfo path.
        VINFO_VA = names.get('_boot_progress_panic_vinfo', names['_vinfo'])
    # In the kernel the retained layout has 12 KiB of zero padding right after
    # the image, so the caves sit at fixed offsets from the entry. Kernels built
    # from source do not: the cxxa build fills that range (__LINKEDIT now starts
    # at 0xfffffff007c6c000, past the cave VAs), and a probe written there is
    # never seen per-instruction (it does show in a memory dump). So the cave
    # range is searched for in the patch itself: all five caves, the size their
    # code reaches, and the panic padding all have to be zero file-backed bytes.
    # The fixed VAs remain only as the fallback for the retained layout.
    return names


def cave_span(stage):
    """File bytes the cave of STAGE may occupy (the call cave's .ltorg included)."""
    if stage == 'F':
        return 0x60
    if stage == 'H':
        return 0x10
    return 0x50 if stage == 4 else 0x44


def record_setup(names):
    """Assembly that leaves the record address in x2, or branches to 9f when unavailable.

    The record is a physical range, and by the time this probe runs the kernel is
    running on its own translation tables, so the physical address is only
    reachable through the physmap.  _physmap_base is 0 before arm_vm_init, in
    which case the probe skips the record instead of faulting (a fault here is
    the "instant reset" the panel shows).
    """
    if '_physmap_base' not in names:
        return f'  ldr x2, ={RECORD_BASE:#x}'
    return (f'  ldr x10, ={names["_physmap_base"]:#x}\n'
            f'  ldr x10, [x10]\n'
            f'  cbz x10, 9f\n'
            f'  ldr x2, ={RECORD_BASE:#x}\n'
            f'  add x2, x10, x2')


def place_caves(data, sites, pad):
    """Move the caves into a zero file-backed range; returns the relocated panic padding start.

    PAD is the first address after the caves (where the panic screen may start).
    """
    global PANIC_CAVE_END, CAVES
    wanted = [stage for _, stage, _ in sites]
    if 4 in wanted:
        wanted.append(VALIDATE_CAVE)
    need = {stage: cave_span(stage) for stage in wanted}
    longest = max(need.values())
    # The Mach-O header and load commands live at the start of the first segment
    # and are full of zero fields (UUID, reserved words, padding). A zero run
    # there is not a cave: writing a probe into it rewrites the load commands, and
    # the loader rejects the kernel ("boot refused: Load Error"). Start the search
    # after 32 + sizeofcmds, where the load command table ends.
    header_end = 32 + struct.unpack_from('<I', data, 20)[0]
    candidates = []
    for vmaddr, vmsize, fileoff, filesize in SEGMENTS:
        if not (1 << 48) <= vmaddr:
            continue
        for at in range(vmaddr, vmaddr + min(vmsize, filesize) - longest + 1, 4):
            base = file_offset(at)
            if base < header_end:
                continue
            if any(data[base:base + longest]):
                continue
            candidates.append(at)
    for slots in candidates:
        if slots in CAVES.values():
            continue
        shifted = dict(CAVES)
        shifted.pop(3, None)
        at = slots
        for stage in wanted:
            shifted[stage] = at
            at += CAVE_SIZE
        end = at
        if pad is not None:
            if any(data[file_offset(end):file_offset(end) + 0x1000]):
                continue
        CAVES = shifted
        PANIC_CAVE_END = end
        return end
    raise SystemExit('No zero range in this kernel is large enough for the caves')


def file_offset(va):
    for vmaddr, vmsize, fileoff, filesize in SEGMENTS:
        if vmaddr <= va < vmaddr + min(vmsize, filesize):
            return fileoff + (va - vmaddr)
    raise SystemExit(f'{va:#x} is not in a file-backed segment of this kernel')


def branch(from_va, to_va):
    delta = (to_va - from_va) // 4
    if (to_va - from_va) % 4 or not -(1 << 25) <= delta < (1 << 25):
        raise SystemExit('Branch out of range')
    return 0x14000000 | (delta & 0x3FFFFFF)


def assemble(source, va, symbols, workdir):
    asm, obj, elf, binary = (workdir / name for name in ('cave.S', 'cave.o', 'cave.elf', 'cave.bin'))
    asm.write_text(source)
    clang = tool('clang')
    lld = tool('ld.lld')
    objcopy = tool('llvm-objcopy')
    readelf = tool('llvm-readelf')
    subprocess.run([clang, '--target=aarch64-none-elf', '-c', asm, '-o', obj], check=True)
    subprocess.run([lld, f'-Ttext={va:#x}', *[f'--defsym={name}={value:#x}' for name, value in symbols.items()], '-e', '_start', obj, '-o', elf], check=True)
    # The linker keeps the ELF headers in front of the first section, so a plain
    # binary dump starts before the code. Read the section's address back and
    # cut the dump to exactly the bytes that belong at VA: writing the dump as
    # is puts every instruction at the wrong address (observed on 2026-12-08:
    # the cave moved to a relocated range held the bytes from +8 on).
    for line in subprocess.run([readelf, '-S', '-W', elf], capture_output=True, text=True, check=True).stdout.splitlines():
        parts = line.replace('[', ' ').replace(']', ' ').split()
        if len(parts) >= 4 and parts[1] == '.text':
            load = int(parts[3], 16)
            size = int(parts[5], 16)
            break
    else:
        raise SystemExit('Cannot find where the linker put .text')
    subprocess.run([objcopy, '-O', 'binary', elf, binary], check=True)
    raw = binary.read_bytes()
    start = load - va
    if start < 0 or start >= len(raw):
        raise SystemExit(f'Cave .text at {load:#x} does not contain {va:#x}')
    return raw[start:start + min(size, len(raw) - start)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('kernel', type=Path, help='the COPY of the kernel to patch in place')
    parser.add_argument('--reset-delay', type=int, default=6, help='seconds before the reset')
    parser.add_argument('--reset-after', metavar='SYMBOL', help='place the reset after this call in arm_init instead of stage 3')
    parser.add_argument('--reset-before', action='store_true', help='reset at the call site before invoking SYMBOL (requires --reset-after)')
    parser.add_argument('--panic-screen', action='store_true', help='draw panic() messages on the screen')
    parser.add_argument('--panic-record', metavar='BASE:SIZE',
                        help='also copy the message into this physical range, for the firmware to read back')
    parser.add_argument('--no-reset', action='store_true', help='no reset probe at all')
    parser.add_argument('--no-record', action='store_true',
                        help='stage 4 without the record write: call, then wait and reset (tells "returned" from "hung")')
    parser.add_argument('--fill-entry', action='store_true', help='milestone 0: fill the panel green at the first kernel instruction and hang')
    parser.add_argument('--fill-at', choices=['entry', 'pre-mmu', 'post-mmu'], default=None,
                        help='fill the panel green and hang at the named checkpoint (implies --fill-entry for "entry")')
    parser.add_argument('--hang-at', metavar='SYMBOL',
                        help='freeze at the first instruction of SYMBOL: the phone stops resetting iff control reaches it')
    parser.add_argument('--occurrence', type=int, default=1, help='which call to SYMBOL (1 = first)')
    parser.add_argument('--in', dest='function', default='_arm_init', help='function that makes the call (default _arm_init)')
    args = parser.parse_args()
    if args.reset_before and not args.reset_after:
        raise SystemExit('--reset-before requires --reset-after')
    if args.panic_record:
        if not args.panic_screen:
            raise SystemExit('--panic-record is written by the panic screen; add --panic-screen')
        try:
            base, size = (int(part, 0) for part in args.panic_record.split(':'))
        except ValueError:
            raise SystemExit('--panic-record takes BASE:SIZE in hexadecimal, for example 0xac300000:0x100000')
        if base % 0x1000 or not 0x1000 <= size <= 0x100000 or base + size > (1 << 48):
            raise SystemExit(f'--panic-record {base:#x}:{size:#x} is not a 4 KiB aligned range of 4 KiB..1 MiB')
        globals()['PANIC_RECORD'] = (base, size)
    data = bytearray(args.kernel.read_bytes())
    load_segments(data)
    if args.fill_entry or args.fill_at:
        # Milestone ladder: does control reach the named checkpoint?  Paint the
        # whole panel green and hang.  A solid green screen means yes; the menu,
        # a red/blue relay panel, or black means no.
        rebase(args.kernel, data)
        where = args.fill_at or 'entry'
        if where == 'entry':
            site_va, args_reg, label = ENTRY_VA, 'x0', 'the first kernel instruction'
            expect = None
        elif where == 'pre-mmu':
            site_va, args_reg, label = MMU_ENABLE_VA, 'x20', 'just before the MMU is enabled'
            expect = 0xD5181000
        else:
            site_va, args_reg, label = AFTER_MMU_VA, 'x20', 'just after the MMU is enabled'
            expect = 0xD2A00600
        if expect is not None:
            got = struct.unpack_from('<I', data, file_offset(site_va))[0]
            if got != expect:
                raise SystemExit(f'{site_va:#x} holds {got:#010x}, expected {expect:#010x}: not the kernel these probes are for')
        CAVES['F'] = 0xFFFFFFF00B9D0500
        sites = [(site_va, 'F', {})]
        place_caves(data, sites, None)
        with tempfile.TemporaryDirectory() as tmp:
            code = assemble(SOURCES['F'].format(args=args_reg), CAVES['F'], {}, Path(tmp))
            if len(code) > CAVE_SIZE:
                raise SystemExit(f'fill code is {len(code)} bytes, over the {CAVE_SIZE}-byte cave')
            data[file_offset(CAVES['F']):file_offset(CAVES['F']) + len(code)] = code
        struct.pack_into('<I', data, file_offset(site_va), branch(site_va, CAVES['F']))
        args.kernel.write_bytes(data)
        print(f'patched {args.kernel.name}: fill the panel green and hang at {label} (cave {CAVES["F"]:#x})')
        return
    if args.hang_at:
        # Reachability: replace the first instruction of SYMBOL with a permanent
        # wfe loop.  If the phone stops resetting and stays frozen, control
        # reached the symbol; if it keeps rebooting into Android, it did not.
        names = rebase(args.kernel, data)
        if args.hang_at not in names:
            raise SystemExit(f'{args.hang_at} is not a symbol in this kernel')
        site_va = names[args.hang_at]
        CAVES['H'] = 0xFFFFFFF00B9D0500
        sites = [(site_va, 'H', {})]
        place_caves(data, sites, None)
        with tempfile.TemporaryDirectory() as tmp:
            code = assemble(SOURCES['H'], CAVES['H'], {}, Path(tmp))
        data[file_offset(CAVES['H']):file_offset(CAVES['H']) + len(code)] = code
        struct.pack_into('<I', data, file_offset(site_va), branch(site_va, CAVES['H']))
        args.kernel.write_bytes(data)
        print(f'patched {args.kernel.name}: freeze at {args.hang_at} ({site_va:#x}), cave {CAVES["H"]:#x}')
        return
        if not 1 <= args.reset_delay <= 3600:
            parser.error('--watchdog-wait requires --reset-delay in 1..3600')
        entry = unixthread_pc(data)
        cave = entry + 4
        offset = file_offset(cave)
        if struct.unpack_from('<I', data, file_offset(entry))[0] >> 26 != 0b000101:
            raise SystemExit('Require the branch-only kernel entry')
        source = f'''.text
.global _start
_start:
  mrs x1, cntpct_el0
  mrs x2, cntfrq_el0
  mov x3, #{args.reset_delay}
  madd x2, x2, x3, x1
1:
  isb
  mrs x1, cntpct_el0
  cmp x1, x2
  b.lo 1b
  movz w0, #0x0009
  movk w0, #0x8400, lsl #16
  mov x1, xzr
  mov x2, xzr
  mov x3, xzr
  smc #0
2:
  wfe
  b 2b
'''
        with tempfile.TemporaryDirectory() as tmp:
            code = assemble(source, cave, {}, Path(tmp))
        if len(code) > 0x100:
            raise SystemExit('Watchdog probe exceeds the entry padding')
        if len(data[offset:offset + len(code)]) != len(code) or any(data[offset:offset + len(code)]):
            raise SystemExit('Kernel entry padding must be empty across the watchdog probe')
        data[offset:offset + len(code)] = code
        struct.pack_into('<I', data, file_offset(entry), branch(entry, cave))
        args.kernel.write_bytes(data)
        print(f'Watchdog wait at kernel entry; PSCI fallback after {args.reset_delay}s')
        return
    kernel_names = rebase(args.kernel, data)

    def word(va):
        return struct.unpack_from('<I', data, file_offset(va))[0]

    expected = {ENTRY_VA: branch(ENTRY_VA, START_FIRST_CPU), MMU_ENABLE_VA: 0xD5181000, AFTER_MMU_VA: 0xD2A00600}
    for va, value in expected.items():
        if word(va) != value:
            raise SystemExit(f'{va:#x} holds {word(va):#010x}, expected {value:#010x}: not the kernel these probes are for')
    # The cave VAs are checked where they are used (or replaced by place_caves()),
    # because a kernel built from source need not keep the padding they point at.

    # (site, cave stage, symbols the cave is linked with)
    sites = [(ENTRY_VA, 1, {'target': START_FIRST_CPU}),
             (MMU_ENABLE_VA, 2, {'target': MMU_ENABLE_VA + 4})]
    # Stages 1 and 2 paint and continue, so their caves are small; they are
    # checked against their own size and replaced like the rest if filled.
    check = {1: 0x60, 2: 0x60}
    if args.no_reset:
        description = 'no reset probe'
    elif args.reset_after:
        symbols = kernel_symbols(args.kernel)
        call_va, callee = find_call(data, symbols, args.function, args.reset_after, args.occurrence)
        sites.append((call_va, 4, {'callee': callee, 'target': call_va + 4, 'next': CAVES[VALIDATE_CAVE]}))
        description = f'stage 4 reset {"before" if args.reset_before else "after"} call #{args.occurrence} to {args.reset_after} in {args.function} (at {call_va:#x})'
    else:
        sites.append((AFTER_MMU_VA, 3, {'target': AFTER_MMU_VA + 4}))
        description = f'stage 3 reset {args.reset_delay} s after the MMU is on'

    if any(data[file_offset(CAVES[stage]):file_offset(CAVES[stage]) + cave_span(stage)]
           for _, stage, _ in sites if stage in CAVES) or \
            any(data[file_offset(CAVES[stage]):file_offset(CAVES[stage]) + CAVE_SIZE]
                for stage in ((VALIDATE_CAVE,) if 4 in [s for _, s, _ in sites] else ())):
        # The fixed VAs are not padding in this kernel: move the caves to a zero
        # range instead of writing into something that is already there.
        place_caves(data, sites, PANIC_CAVE_END if args.panic_screen else None)
        for _, stage, symbols in sites:
            if stage == 4 and 'next' in symbols:
                symbols['next'] = CAVES[VALIDATE_CAVE]

    with tempfile.TemporaryDirectory() as tmp:
        for site, stage, symbols in sites:
            if stage == 4 and args.reset_before:
                source = RESET_BEFORE
            else:
                key = '4n' if (stage == 4 and args.no_record) else stage
                source = SOURCES[key].format(ticks=TIMEBASE * args.reset_delay, record=f'{RECORD_BASE:#x}',
                                               end_lo=f'{RECORD_END & 0xffff:#x}', end_hi=f'{RECORD_END >> 16:#x}',
                                               delay_s=0x300000, record_setup=record_setup(kernel_names))
            code = assemble(source, CAVES[stage], symbols, Path(tmp))
            if len(code) > CAVE_SIZE:
                raise SystemExit(f'Stage {stage} code is too large')
            data[file_offset(CAVES[stage]):file_offset(CAVES[stage]) + len(code)] = code
        if any(stage == 4 for _, stage, _ in sites) and not args.reset_before:
            # Stage 4 only calls, records and branches here; the wait and the
            # reset live in cave 5, which no site points at directly. Build it
            # too, or the branch lands in the zero padding.
            source = SOURCES[VALIDATE_CAVE].format(ticks=TIMEBASE * args.reset_delay, record=f'{RECORD_BASE:#x}',
                                                   end_lo=f'{RECORD_END & 0xffff:#x}', end_hi=f'{RECORD_END >> 16:#x}',
                                                   delay_s=0x300000)
            code = assemble(source, CAVES[VALIDATE_CAVE], {}, Path(tmp))
            if len(code) > CAVE_SIZE:
                raise SystemExit(f'Stage {VALIDATE_CAVE} code is too large')
            data[file_offset(CAVES[VALIDATE_CAVE]):file_offset(CAVES[VALIDATE_CAVE]) + len(code)] = code
    for site, stage, _ in sites:
        struct.pack_into('<I', data, file_offset(site), branch(site, CAVES[stage]))
    if args.panic_screen:
        # Right after the last probe cave in use, so the padding is shared as tightly as possible.
        used = [stage for _, stage, _ in sites]
        if 4 in used:
            used.append(VALIDATE_CAVE)
        PANIC_CAVE = max(CAVES[stage] for stage in used) + CAVE_SIZE
        if word(PANIC_VA) in (0, 0xFFFFFFFF) or any(data[file_offset(PANIC_CAVE):file_offset(PANIC_CAVE_END)]):
            raise SystemExit('panic() or the panic screen padding is not as expected')
        with tempfile.TemporaryDirectory() as tmp:
            code, load, entry = assemble_c(ROOT / 'scripts/xnu-panic-screen.c', PANIC_CAVE, Path(tmp), kernel_names)
            common_entry = panic_common_entry(Path(tmp), code, load)
        if load + len(code) > PANIC_CAVE_END:
            raise SystemExit(f'panic screen is {len(code):#x} bytes at {load:#x}, the padding ends at {PANIC_CAVE_END:#x}')
        if any(data[file_offset(load):file_offset(load) + len(code)]):
            raise SystemExit(f'Padding at {load:#x} is not empty')
        data[file_offset(load):file_offset(load) + len(code)] = code
        struct.pack_into('<I', data, file_offset(PANIC_VA), branch(PANIC_VA, entry))
        common = kernel_names.get('_panic_trap_to_debugger')
        if common is None or word(common) in (0, 0xFFFFFFFF):
            raise SystemExit('Common panic funnel is missing; refuse a partially covered panic screen')
        struct.pack_into('<I', data, file_offset(common), branch(common, common_entry))
        description += f', panic screen ({len(code):#x} bytes at {entry:#x}; common funnel at {common:#x})'
        if PANIC_RECORD:
            description += f', record at {PANIC_RECORD[0]:#x}'
    args.kernel.write_bytes(data)
    print(f'patched {args.kernel.name}: stage 1 blue bar, stage 2 magenta bar, {description}')

if __name__ == '__main__':
    main()
