# The kernel's last words after a crash
**Not switched on in 27.1.0** (`CRASH_LOG` in `runtime/wc_parts.py`): it waits for its test on each board.

The journal is in memory and reaches the card only at a proper shutdown, so a crash takes its own explanation with it. This keeps it:

1. The kernel argument `reserve_mem=1M:4096:wcoops` sets a megabyte aside, at the same place on every start.
2. When the kernel panics, its module `ramoops` writes the last log there.
3. At the next start `wc-crash-log.service` moves it to `/data/wlan-commander/crashes/crash-N.txt`, readable by root only, and keeps the newest five.

It survives a restart, not a power cut. A board that hangs without a panic leaves nothing.

| Board | State |
|---|---|
| Raspberry Pi | tried on a Pi 5: 59 KB, back after 56 s |
| Dragon Q8B | not tried. Its firmware may clear the memory |
| NanoPi Zero2, Cubie A7Z and A7S | not possible yet: they take their kernel arguments from the start record on the card, which an update doesn't change |

For those boards the next kernel can read the argument from the end of the initrd instead ("bootconfig"). That was tried in a virtual machine only.

Tests: `tests/test_crash_log.py`.
