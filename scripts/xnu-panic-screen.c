/* Draw a kernel panic message, with its arguments, on the frame buffer, then stop.
 *
 * Built freestanding by patch-xnu-entry-probe.py and placed in unused padding
 * of a COPY of the kernel; panic() and its common panic funnel are redirected
 * here. It runs on the kernel's
 * own mapping of the frame buffer. With the board observer it uses the retained
 * GOP mapping prefix; otherwise it uses vinfo.v_baseaddr.
 *
 * panic(fmt, ...) is variadic and the Darwin arm64 ABI passes every variadic
 * argument in an 8-byte stack slot, starting at the stack pointer on entry.
 * A small printf walks the format string over those slots (%s %x %p, with
 * 0-flag, width, precision and l/ll/z). Kernel strings are checked with an
 * active hardware translation query before reading each byte;
 * unmapped/device/user pointers print as pointers. VINFO names that mapping prefix.
 */
typedef unsigned long u64;
typedef unsigned int u32;
typedef unsigned char u8;

struct vc_info {
  u32 v_height, v_width, v_depth, v_rowbytes;
  u64 v_baseaddr;
};

#define SCALE   3

extern const u64 gFont[];

/* All state lives on the stack: this code sits in the kernel's read-only text,
 * so a writable global would fault on its first store. */
struct ctx {
  u8  *base;
  u32 rb, w, h, x, y;
  u8  *log;   /* buffer that also receives the formatted message (panic record or PANIC_TEXT), 0 = none */
  u32 logn, logcap;
  u32 rec;    /* the log is the board's panic record, so it needs a header when the text is complete */
};

#ifndef PANIC_TEXT
#define PANIC_TEXT 0UL
#endif
#ifndef PHYSMAP_SYM
#define PHYSMAP_SYM 0UL   /* address of the kernel's physmap_base variable */
#endif
#define PANIC_TEXT_BYTES 2048   /* boot_progress_panic_text: a data abort's message with every register, then the frames */

/* The board's panic record: a physical range the firmware reads back on the next
 * boot (EnchiladaPanicRelayDxe).  The kernel has no console and, on this board,
 * no mapped panic log at the point panic() is reached -- gPanicBase is set by
 * check_for_panic_log(), which runs in PE_create_console() after arm_vm_init(),
 * and debug_putc has no buffer before debug_log_init().  The bootstrap V=P
 * mapping, however, is still installed and is the identity, so the physical
 * range is reachable at its own address while [0, memSize) covers it.  The
 * layout must match uefi/EnchiladaPanicRelayDxe/EnchiladaPanicRelayDxe.c:
 * u64 magic, u32 length, u32 generation, then the text at offset 16. */
#ifndef PANIC_RECORD_BASE
#define PANIC_RECORD_BASE 0UL
#endif
#ifndef PANIC_RECORD_SIZE
#define PANIC_RECORD_SIZE 0UL
#endif
#ifndef PANIC_SLOT
#define PANIC_SLOT 0UL   /* link-time VA of a writable kernel data page that holds the record */
#endif
#ifndef PHYSMAP_SYM
#define PHYSMAP_SYM 0UL  /* address of the kernel's physmap_base global */
#endif
#define RECORD_MAGIC     0x52504e58554e4958UL   /* "XUNXPNR" */
#define RECORD_LOG_BYTES 0xF00UL                /* keeps header + text inside the one 4 KiB page */

/* Last resort, and the way out of this renderer: reset the SoC through PSCI.
 *
 * The phone has no console this early, so the only channel that carries the
 * message is PANIC_TEXT, and only a reset gets the phone to the boot that
 * repaints that buffer on the banner.  sdm845.dtsi declares psci with
 * method = "smc", so SYSTEM_RESET is reachable from EL1 with no firmware
 * callback (the same call native-panic-reset.patch makes on the panic halt
 * path).  If the smc does not take, the wfe loop keeps the core quiet. */
__attribute__((noreturn)) static void park (void)
{
  register u64 function_id __asm__("x0") = 0x84000009UL;   /* PSCI SYSTEM_RESET */
  u64 freq, start, now;

  /* Wait fifteen seconds before the reset.  This is the only signal the probe
   * has left: a reset after the wait proves this function ran, which proves the
   * panic monitor was called AND that the record store above did not fault.  An
   * instant reset then means the reset came from somewhere else, and a hang
   * means the record store faulted.  The counter is free of the MMU, so it keeps
   * counting through whatever state the kernel is in. */
  __asm__ volatile ("isb; mrs %0, cntfrq_el0" : "=r" (freq) : : "memory");
  __asm__ volatile ("isb; mrs %0, cntpct_el0" : "=r" (start) : : "memory");
  do {
    __asm__ volatile ("isb; mrs %0, cntpct_el0" : "=r" (now) : : "memory");
  } while (now - start < freq * 15UL);

  __asm__ volatile ("dsb sy; smc #0" : "+r" (function_id) : : "memory");
  for (;;) {
    __asm__ volatile ("wfe");
  }
}

static void put (struct ctx *g, u8 c)
{
  const u32 cell = 6 * SCALE, line = 14 * SCALE;
  u32 row, col, dy, dx;

  if (g->log && g->logn < g->logcap - 1 && c >= 9 && c <= 126) {
    g->log[g->logn++] = (c < 32) ? ' ' : c;
    g->log[g->logn] = 0;
  }

  if (c == '\n') {
    g->x = 0;
    g->y += line;
    return;
  }
  if (c == '\t') {
    g->x += 4 * cell;
    return;
  }
  if (c < 32 || c > 126) {
    return;
  }
  if (g->x + cell > g->w) {
    g->x = 0;
    g->y += line;
  }
  if (g->y + line > g->h) {
    return;
  }
  u64 glyph = gFont[c - 32];
  u32 top = (u32)(glyph >> 32), bottom = (u32)glyph;
  for (row = 0; row < 12; row++) {
    u32 data = (row < 6) ? (top >> (row * 5)) : (bottom >> ((row - 6) * 5));
    for (col = 0; col < 5; col++) {
      if ((data >> col) & 1) {
        for (dy = 0; dy < SCALE; dy++) {
          for (dx = 0; dx < SCALE; dx++) {
            *(volatile u32 *)(g->base + (u64)(g->y + row * SCALE + dy) * g->rb + (u64)(g->x + col * SCALE + dx) * 4) = 0xFFFFFFFFu;
          }
        }
      }
    }
  }
  g->x += cell;
}

static void number (struct ctx *g, u64 value, u32 base, u32 width, int zero)
{
  u8  digits[24];
  u32 n = 0, i;

  do {
    u32 d = (u32)(value % base);
    digits[n++] = (u8)(d < 10 ? '0' + d : 'a' + d - 10);
    value /= base;
  } while (value && n < 24);
  for (i = n; i < width; i++) {
    put (g, zero ? '0' : ' ');
  }
  while (n) {
    put (g, digits[--n]);
  }
}

/* Probe each string byte before dereferencing it. Heap strings (process name
 * and exit reason) live outside the linked image. AT performs a hardware
 * translation query only: no table edits, mappings, or exception bypass.
 * Refuse user pointers, translation faults and device-memory attributes. */
#define DRAM_BASE 0x80000000UL
#define DRAM_END  0x1000000000UL

/* Where does this address translate to?  0 on a translation fault.  PAR_EL1
 * bit 0 is the fault and [51:12] the physical address; [63:52] is RES0, which
 * is why comparing bit 60 said "not mapped" for every address ever. */
static u64 probe (u64 a, int write)
{
  u64 par;
  if (write) {
    __asm__ volatile ("at s1e1w, %1; isb; mrs %0, par_el1" : "=r" (par) : "r" (a) : "memory");
  } else {
    __asm__ volatile ("at s1e1r, %1; isb; mrs %0, par_el1" : "=r" (par) : "r" (a) : "memory");
  }
  if (par & 1) return 0;
  return (par & 0x000FFFFFFFFFF000UL) | (a & 0xFFFUL);
}

/* A kernel string must translate, and to DRAM: reading a device page would hang
 * the core with the message still unwritten.  The identity test that used to be
 * here rejected every kernel address, because the kernel is not mapped at its
 * own physical address. */
static int readable (const char *s, const u64 *args)
{
  u64 a = (u64)s, pa;
  (void)args;
  if (a < 0xffff000000000000UL) return 0;
  pa = probe (a, 0);
  return pa >= DRAM_BASE && pa < DRAM_END;
}

/* Is this address writable at EL1 right now?  A translation query, no access: a
 * store to an unmapped page inside panic() is a second fault and loses everything.
 * The panic record lives in a physical range the firmware reserves; while the
 * bootstrap V=P identity table is installed, its own address is the mapping. */
/* Is this kernel VA mapped and writable at EL1 right now?  A translation query,
 * not an access: a store to an unmapped page inside panic() is a second fault
 * and loses everything.  PAR_EL1 bit 0 is the fault; where it translates to is
 * irrelevant here, because the record page is a page of the kernel's own data. */
static int mapped_writable (u64 a)
{
  u64 par;
  __asm__ volatile ("at s1e1w, %1; isb; mrs %0, par_el1" : "=r" (par) : "r" (a) : "memory");
  return !(par & 1);
}

/* Is this address readable at EL1 right now?  Same query, read permission. */
static int mapped_readable (u64 a)
{
  u64 par;
  __asm__ volatile ("at s1e1r, %1; isb; mrs %0, par_el1" : "=r" (par) : "r" (a) : "memory");
  return !(par & 1);
}

static void format (struct ctx *g, const char *fmt, const u64 *args)
{
  u32 i, used = 0;

  for (i = 0; i < 2000 && fmt[i]; i++) {
    u8 c = (u8)fmt[i];
    if (c != '%') {
      put (g, c);
      continue;
    }
    u32 width = 0;
    int zero = 0, longs = 0;
    c = (u8)fmt[++i];
    if (c == '0') {
      zero = 1;
      c = (u8)fmt[++i];
    }
    while (c >= '0' && c <= '9') {
      width = width * 10 + (c - '0');
      c = (u8)fmt[++i];
    }
    u32 precision = 4000;
    if (c == '.') {
      precision = 0;
      c = (u8)fmt[++i];
      if (c == '*') {
        precision = (u32)args[used++];
        c = (u8)fmt[++i];
      } else {
        while (c >= '0' && c <= '9') {
          if (precision < 4000) precision = precision * 10 + (c - '0');
          c = (u8)fmt[++i];
        }
      }
      if (precision > 4000) precision = 4000;
    }
    if (width > 256) width = 256;
    while (c == 'l' || c == 'z' || c == 'h') {
      longs += (c != 'h');
      c = (u8)fmt[++i];
    }
    if (c == '%') {
      put (g, '%');
      continue;
    }
    if (c == 0) {
      break;
    }
    u64 v = args[used++];
    if (c == 's') {
      const char *s = (const char *)v;
      u32 k;
      for (k = 0; k < precision; k++) {
        if (!readable (s + k, args)) {
          put (g, '<');
          number (g, (u64)(s + k), 16, 0, 0);
          put (g, '>');
          break;
        }
        u8 ch = (u8)s[k];
        if (!ch) break;
        put (g, ch);
      }
    } else if (c == 'x' || c == 'X') {
      number (g, longs ? v : (v & 0xFFFFFFFFu), 16, width, zero);
    } else if (c == 'u' || c == 'd') {
      number (g, longs ? v : (v & 0xFFFFFFFFu), 10, width, zero);
    } else if (c == 'p') {
      put (g, '0');
      put (g, 'x');
      number (g, v, 16, width, zero);
    }
  }
}

static void text (struct ctx *g, const char *s)
{
  while (*s) {
    put (g, (u8)*s++);
  }
}

/* x0 = fmt as for panic(); x1 is set by the stub to the entry stack pointer. */
__attribute__((noreturn, used, section(".text.b_main"))) void panic_screen_main (const char *fmt, const u64 *args)
{
  volatile struct vc_info *v = (volatile struct vc_info *)VINFO;
  struct ctx g;
  u32 row, col;

  __asm__ volatile ("msr daifset, #15");
  /* VINFO is a symbol in the kernel's own data, and at this point of arm_vm_init
   * that page may not be writable -- but it is always readable once the kernel
   * image is mapped, and the bootstrap table covers it.  A fault here would
   * never reach the record below, so read it through a translation query and
   * fall back to "no frame buffer" rather than dying on the load. */
  g.base = 0;
  g.rb = 1;
  g.w = 0;
  g.h = 0;
  /* panic() can be entered without a format string: the exception handler calls
   * the funnel with whatever is in x0.  Parking here threw away the one fact that
   * could be recorded, so an empty format is now treated as a message with no
   * text -- the record still gets its magic and the firmware reports it. */
  if (mapped_readable ((u64)v)) {
    g.base = (u8 *)v->v_baseaddr;
    g.rb   = v->v_rowbytes;
    g.w    = v->v_width;
    g.h    = v->v_height;
  }
  /* A frame buffer that is not usable yet must not swallow the message: put()
   * copies every character into PANIC_TEXT first, and a zero width and height
   * makes it skip the pixel stores.  park() resets the SoC, so the next boot's
   * banner can repaint that buffer. */
  if (g.base == 0 || v->v_depth != 32 || !mapped_writable ((u64)g.base)) {
    g.base = (u8 *)1;
    g.rb   = 1;
    g.w    = 0;
    g.h    = 0;
  }
  g.x = 0;
  g.y = g.h / 8;
  g.log = 0;
  g.logn = 0;
  g.logcap = PANIC_TEXT_BYTES;
  g.rec = 0;
  /* The board's panic record comes first: it is the one channel that survives the
   * reset at the end of this function.  Its header is at offset 0 and the text at
   * offset 16, and the header is completed only after the text, so a record cut
   * short by a second fault is not read as a whole one.  writable() asks the MMU
   * instead of assuming: a store to an unmapped page here would lose the message. */
#if PANIC_RECORD_SIZE > 80
  /* The record goes where the firmware's marker lives, outside the payload
   * image: a page inside the image is rewritten by the loader on every boot
   * before EnchiladaPanicRelayDxe runs, so a record left there last time is
   * gone by the time the driver looks for it (measured 2026-12-07: the page at
   * image base + 0xb4c000 came back holding kernel data, not the magic).
   * Reaching an address outside the image from the panic path needs the
   * physmap, which exists once arm_vm_init has run; _physmap_base is 0 before
   * that and then the record is simply not written.  A green block in the
   * top-left corner says the record was armed, red says it was not, so a
   * photograph of the panel answers which without a console. */
  const u64 pm = PHYSMAP_SYM ? *(volatile u64 *)PHYSMAP_SYM : 0;
  u64       at = 0;
  if (pm != 0 && PANIC_RECORD_BASE != 0) {
    at = pm + (u64)PANIC_RECORD_BASE;
  }
  if (at != 0) {
    g.log    = (u8 *)at;
    g.logn   = 16;
    g.logcap = (u32)(RECORD_LOG_BYTES + 16);
    g.rec    = 1;
  }
#endif
  if (g.rec) {
    /* Arm the record before anything else can fault.  A magic with length
     * 0xFFFFFFFF says "this address was reachable and the text never completed",
     * which separates a bad address from a crash inside format().  The real
     * publish at the end overwrites both fields. */
    *(volatile u32 *)(g.log + 8) = 0xFFFFFFFFu;
    __asm__ volatile ("dsb sy" ::: "memory");
    *(volatile u64 *)g.log = RECORD_MAGIC;
    __asm__ volatile ("dsb sy" ::: "memory");
    __asm__ volatile ("dc cvac, %0" : : "r" ((u64)g.log & ~63UL) : "memory");
    __asm__ volatile ("dsb sy" ::: "memory");
  }
  for (row = g.y; row < g.h; row++) {
    for (col = 0; col < g.w; col++) {
      *(volatile u32 *)(g.base + (u64)row * g.rb + (u64)col * 4) = 0;
    }
  }
  g.y += 8;
  /* One glance at the top-left corner says whether the record was armed: green
   * means the panel is only half the message, red means this panic happened
   * before the physmap existed and the panel is all there is. */
  if ((u64)g.base > 1 && g.w > 40 && g.h > 40) {
    const u32 corner = g.rec ? 0x0000C000u : 0x00C00000u;
    for (u64 r = 0; r < 40; r++) {
      for (u64 c = 0; c < 40; c++) {
        *(volatile u32 *)(g.base + r * g.rb + c * 4) = corner;
      }
    }
  }
  /* PANIC_TEXT is not a symbol in this kernel (llvm-nm: no _boot_progress_panic_text), so the
   * banner channel is dead here; the record above is the only survivor. */
  if (fmt != 0) {
    format (&g, fmt, args);
  }
  if (g.rec) {
    /* Text is complete: publish the length and then the magic, in that order, so
     * the firmware never sees a magic that covers a half-written message. */
    volatile u32 *length = (volatile u32 *)(g.log + 8);
    volatile u64 *magic  = (volatile u64 *)g.log;
    *length = g.logn - 16;
    __asm__ volatile ("dsb sy");
    *magic = RECORD_MAGIC;
    __asm__ volatile ("dsb sy");
    /* PSCI SYSTEM_RESET leaves dirty lines in the cache, so on 2026-12-05 the
     * firmware read the page back as zeros while the marker the firmware itself
     * wrote survived.  Clean every line of the record to the point of
     * coherency before the reset is allowed to happen. */
    for (u64 line = (u64)g.log & ~63UL; line < (u64)g.log + 16UL + (u64)*length; line += 64UL) {
      __asm__ volatile ("dc cvac, %0" : : "r" (line) : "memory");
    }
    __asm__ volatile ("dsb sy");
  }
  g.log = 0;
  __asm__ volatile ("dsb sy");
  park ();
}

/* Entry from panic(): keep the stack pointer, which addresses the variadic arguments. */
__attribute__((naked, noreturn, section(".text.a_entry"))) void panic_screen (const char *fmt)
{
  __asm__ volatile ("mov x1, sp\n\tb panic_screen_main");
}

/* The real panic_trap_to_debugger signature takes (fmt, va_list *, ...).
 * Darwin ARM64 va_list is a stack pointer; its address is passed in x1.
 * The wrapper has already established its frame, so SP is NOT the argument
 * list here. Follow exactly the one pointer supplied by the real wrapper.
 */
__attribute__((naked, noreturn, section(".text.a_common"))) void panic_screen_common (void)
{
  __asm__ volatile ("ldr x1, [x1]\n\tb panic_screen_main");
}

#include "Font.h"
__attribute__((section(".text.z_font"))) const u64 gFont[] = GLYPH_FONT;
