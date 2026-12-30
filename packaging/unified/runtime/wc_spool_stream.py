#!/usr/bin/env python3
"""
wc-spool-stream: UFS-backed ring-buffer & adaptive SSH mux streamer for A7Z edge sensors.

Decouples radio capture/DSP (wc-wideband-rx or wc-edge-stream) from slow or flaky SSH
links (Bluetooth PAN, congested Wi-Fi, USB 2.0 OTG Ethernet):
  - Type 1 (Radiotap) packets use rotating 16 MB disk segments under /data/wc-spool/.
    Capture is independent of SSH; a full bounded spool counts overwritten unread bytes.
  - Type 2 (FFT spectrum) frames use a latest-per-center slot so slow links always
    render real-time RF/waterfall without falling behind.
  - Optional --max-kbps paces SSH output for low-bandwidth links (e.g. Bluetooth).
  - Optional --pcap writes a standard DLT_IEEE802_11_RADIO PCAP simultaneously to /data.

Wire format (identical to wc-edge-stream / wc-wideband-rx):
  [magic "WC" 2B][type 1B][len 4B LE][payload]
"""

import argparse
import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque

SEG_MAX_BYTES = 16 * 1024 * 1024  # 16 MB per UFS ring segment


def detect_mt7921() -> bool:
    if not os.path.isfile("/usr/local/bin/wc-wideband-rx"):
        return False
    try:
        out = subprocess.check_output(["lsusb"], stderr=subprocess.DEVNULL, text=True, timeout=2)
        return "0e8d:7961" in out.lower()
    except Exception:
        return False


def build_producer_cmd(args) -> list:
    # A plugged-in dongle may carry management traffic. SDR detaches its kernel
    # driver, so discovery alone must never opt the device into that operation.
    use_sdr = args.mode == "sdr"
    if use_sdr:
        centers = args.centers
        if not centers:
            parts = []
            bset = {b.strip() for b in args.bands.split(",")}
            if "2.4" in bset or "all" in bset:
                parts.append("2437")
            if "5" in bset or "all" in bset:
                parts.append("5210,5290,5530,5610,5690,5775")
            if "6" in bset or "all" in bset:
                parts.append("5985,6065,6145,6225,6305,6385,6465,6545,6625,6705,6785,6865,6945,7025,7105")
            centers = ",".join(parts) or "2437"
        cmd = [
            "/usr/local/bin/wc-wideband-rx",
            "--centers", centers,
            "--rate", "80",
            "--dwell-ms", str(args.dwell_ms),
            "--duration", str(args.duration),
            "--gain", "high",
            "--squelch", "0",
            "--quiet",
            "--mux-stdout",
        ]
        if args.mgmt_only:
            cmd.append("--mgmt-only")
        return cmd
    cmd = [
        "/usr/local/bin/wc-edge-stream",
        "--iface", args.iface,
        "--bands", args.bands,
        "--dwell-ms", str(args.dwell_ms),
        "--duration", str(args.duration),
        "--format", "mux",
    ]
    if args.mgmt_only:
        cmd.append("--mgmt-only")
    return cmd


class UfsRingSpool:
    """Bounded disk ring with counted overflow and latest-only FFT slots."""

    def __init__(self, spool_dir: str, max_bytes: int, pcap_path: str | None = None):
        self.spool_dir = spool_dir
        self.max_bytes = max(SEG_MAX_BYTES * 2, max_bytes)
        os.makedirs(os.path.dirname(spool_dir) or ".", exist_ok=True)
        # A new session must never truncate an existing session or delete its files.
        os.mkdir(spool_dir, mode=0o700)
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)

        # Ordered list of [seg_id, path, bytes_written]
        self.segments: deque[list] = deque()
        self.next_seg_id = 0
        self.cur_wf = None
        self.cur_seg_bytes = 0
        self.total_spool_bytes = 0

        # Reader cursor: (seg_id, byte_offset)
        self.read_seg_id = 0
        self.read_offset = 0

        # Latest-only FFT slot keyed by center_mhz
        self.latest_fft: dict[int, bytes] = {}
        self.fft_dropped = 0
        self.packets_spooled = 0
        self.bytes_spooled = 0
        self.unread_bytes_dropped = 0
        self.producer_done = False

        self.pcap_fp = None
        if pcap_path:
            os.makedirs(os.path.dirname(pcap_path) or ".", exist_ok=True)
            self.pcap_fp = open(pcap_path, "wb", buffering=65536)
            self.pcap_fp.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 127))

        self._open_new_segment_locked()

    def _seg_path(self, seg_id: int) -> str:
        return os.path.join(self.spool_dir, f"seg_{seg_id:06d}.wcmux")

    def _open_new_segment_locked(self):
        if self.cur_wf is not None:
            self.cur_wf.flush()
            self.cur_wf.close()
        sid = self.next_seg_id
        self.next_seg_id += 1
        path = self._seg_path(sid)
        self.cur_wf = open(path, "wb", buffering=65536)
        self.cur_seg_bytes = 0
        self.segments.append([sid, path, 0])
        self._prune_locked()

    def _prune_locked(self):
        while self.total_spool_bytes > self.max_bytes and len(self.segments) > 1:
            old_sid, old_path, old_sz = self.segments.popleft()
            if old_sid >= self.read_seg_id:
                self.unread_bytes_dropped += max(0, old_sz - (self.read_offset if old_sid == self.read_seg_id else 0))
            self.total_spool_bytes = max(0, self.total_spool_bytes - old_sz)
            try:
                os.unlink(old_path)
            except OSError:
                pass
            if self.read_seg_id <= old_sid and self.segments:
                self.read_seg_id = self.segments[0][0]
                self.read_offset = 0

    def push_packet(self, mtype: int, raw_record: bytes, payload: bytes):
        with self.cond:
            if mtype == 2 and len(payload) >= 10:
                center_mhz = struct.unpack_from("<H", payload, 8)[0]
                if center_mhz in self.latest_fft:
                    self.fft_dropped += 1
                self.latest_fft[center_mhz] = raw_record
                self.cond.notify_all()
                return

            if self.cur_seg_bytes + len(raw_record) > SEG_MAX_BYTES:
                self._open_new_segment_locked()
            self.cur_wf.write(raw_record)
            self.cur_wf.flush()
            self.cur_seg_bytes += len(raw_record)
            self.segments[-1][2] = self.cur_seg_bytes
            self.total_spool_bytes += len(raw_record)
            self.bytes_spooled += len(raw_record)
            self._prune_locked()
            if mtype == 1:
                self.packets_spooled += 1
                if self.pcap_fp is not None and len(payload) > 10:
                    ts_us = struct.unpack_from("<Q", payload, 0)[0]
                    rt = payload[10:]
                    self.pcap_fp.write(
                        struct.pack("<IIII", ts_us // 1_000_000, ts_us % 1_000_000, len(rt), len(rt))
                    )
                    self.pcap_fp.write(rt)
            self.cond.notify_all()

    def mark_done(self):
        with self.cond:
            self.producer_done = True
            if self.cur_wf is not None:
                self.cur_wf.flush()
            if self.pcap_fp is not None:
                self.pcap_fp.flush()
            self.cond.notify_all()

    def pop_batch(self, max_bytes: int = 32768, timeout: float = 0.08) -> tuple[bytes, bool]:
        """Return (chunk_bytes, is_finished). Interleaves latest FFTs + lossless UFS packet spool."""
        out = bytearray()
        with self.cond:
            # Wait until either unread UFS bytes exist, latest FFTs exist, or producer finished
            deadline = time.monotonic() + timeout
            while True:
                has_fft = bool(self.latest_fft)
                has_disk = self._has_unread_locked()
                if has_fft or has_disk or self.producer_done:
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.cond.wait(rem)

            # 1. Drain latest-only FFTs first (fresh real-time RF!)
            if self.latest_fft:
                for rec in self.latest_fft.values():
                    out.extend(rec)
                self.latest_fft.clear()

            # 2. Drain unread UFS segment bytes in order (lossless packets)
            while len(out) < max_bytes:
                seg = self._find_read_segment_locked()
                if seg is None:
                    break
                sid, path, written = seg
                avail = written - self.read_offset
                if avail <= 0:
                    # Advance to next segment if one exists
                    nxt = self._next_segment_id_locked(sid)
                    if nxt is not None:
                        self.read_seg_id = nxt
                        self.read_offset = 0
                        continue
                    break
                try:
                    with open(path, "rb") as rf:
                        rf.seek(self.read_offset)
                        header = rf.read(7)
                        if len(header) != 7 or header[:2] != b"WC":
                            raise ValueError("Corrupt spool record header")
                        size = struct.unpack_from("<I", header, 3)[0]
                        if size > 512 * 1024 or size + 7 > avail:
                            raise ValueError("Corrupt spool record length")
                        # Never split a mux record: a fresh FFT may be prepended to
                        # the next batch and would otherwise land inside its payload.
                        if out and len(out) + 7 + size > max_bytes:
                            break
                        payload = rf.read(size)
                        if len(payload) != size:
                            raise ValueError("Truncated spool record")
                        chunk = header + payload
                except OSError as exc:
                    raise RuntimeError("Unreadable spool segment") from exc
                out.extend(chunk)
                self.read_offset += len(chunk)

            done = self.producer_done and not self.latest_fft and not self._has_unread_locked()
            return bytes(out), done

    def _find_read_segment_locked(self):
        for seg in self.segments:
            if seg[0] == self.read_seg_id:
                return seg
        if self.segments:
            self.read_seg_id = self.segments[0][0]
            self.read_offset = 0
            return self.segments[0]
        return None

    def _next_segment_id_locked(self, sid: int):
        for seg in self.segments:
            if seg[0] > sid:
                return seg[0]
        return None

    def _has_unread_locked(self) -> bool:
        seg = self._find_read_segment_locked()
        if seg is None:
            return False
        if seg[2] > self.read_offset:
            return True
        return self._next_segment_id_locked(seg[0]) is not None

    def backlog_bytes(self) -> int:
        with self.lock:
            total = 0
            for sid, _p, written in self.segments:
                if sid == self.read_seg_id:
                    total += max(0, written - self.read_offset)
                elif sid > self.read_seg_id:
                    total += written
            return total

    def close(self, keep_spool: bool):
        with self.lock:
            if self.cur_wf is not None:
                try:
                    self.cur_wf.flush()
                    self.cur_wf.close()
                except OSError:
                    pass
                self.cur_wf = None
            if self.pcap_fp is not None:
                try:
                    self.pcap_fp.flush()
                    self.pcap_fp.close()
                except OSError:
                    pass
                self.pcap_fp = None
        if not keep_spool:
            shutil.rmtree(self.spool_dir, ignore_errors=True)


def read_exact(stream, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            if buf:
                raise EOFError("Producer truncated a mux record")
            return None
        buf.extend(chunk)
    return bytes(buf)


def main():
    ap = argparse.ArgumentParser(description="UFS-buffered adaptive WC-mux SSH streamer")
    ap.add_argument("--mode", choices=["auto", "sdr", "monitor"], default="auto")
    ap.add_argument("--iface", default="mon0")
    ap.add_argument("--bands", default="2.4,5,6")
    ap.add_argument("--centers", default="")
    ap.add_argument("--dwell-ms", type=int, default=120)
    ap.add_argument("--duration", type=int, default=0)
    ap.add_argument("--mgmt-only", action="store_true")
    ap.add_argument("--spool-dir", default=f"/data/wc-spool/run-{os.getpid()}")
    ap.add_argument("--spool-max-mb", type=int, default=2048)
    ap.add_argument("--max-kbps", type=float, default=0.0, help="0 = unlimited; >0 paces SSH output")
    ap.add_argument("--pcap", default="", help="Optional lossless PCAP tee path on /data")
    ap.add_argument("--keep-spool", action="store_true")
    args = ap.parse_args()

    stop_ev = threading.Event()

    def on_sig(_s, _f):
        stop_ev.set()

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    cmd = build_producer_cmd(args)
    sys.stderr.write("[wc-spool] starting producer: " + " ".join(cmd) + "\n")
    sys.stderr.flush()

    spool = UfsRingSpool(
        args.spool_dir,
        max_bytes=args.spool_max_mb * 1024 * 1024,
        pcap_path=args.pcap or None,
    )

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=sys.stderr, bufsize=0)
    producer_errors = []

    def producer_loop():
        try:
            stdout = proc.stdout
            while not stop_ev.is_set():
                hdr = read_exact(stdout, 7)
                if hdr is None:
                    break
                if hdr[:2] != b"WC":
                    raise ValueError("Producer sent an invalid mux header")
                mtype = hdr[2]
                mlen = struct.unpack_from("<I", hdr, 3)[0]
                if mlen > 512 * 1024:
                    raise ValueError("Producer mux record exceeds its bound")
                payload = read_exact(stdout, mlen) if mlen > 0 else b""
                if payload is None:
                    raise EOFError("Producer omitted a mux payload")
                spool.push_packet(mtype, hdr + payload, payload)
        except Exception as exc:
            producer_errors.append(str(exc))
            sys.stderr.write("[wc-spool] producer failed: " + str(exc) + "\n")
        finally:
            spool.mark_done()

    pt = threading.Thread(target=producer_loop, daemon=True)
    pt.start()

    out = sys.stdout.buffer
    bytes_sent = 0
    t0 = time.monotonic()
    last_log = t0

    try:
        while not stop_ev.is_set():
            chunk, done = spool.pop_batch(max_bytes=32768, timeout=0.08)
            if chunk:
                if args.max_kbps > 0:
                    target_t = t0 + (bytes_sent + len(chunk)) / (args.max_kbps * 1024.0)
                    now = time.monotonic()
                    if target_t > now:
                        stop_ev.wait(target_t - now)
                        if stop_ev.is_set():
                            break
                out.write(chunk)
                out.flush()
                bytes_sent += len(chunk)
            now = time.monotonic()
            if now - last_log >= 5.0:
                last_log = now
                rate = bytes_sent / 1024.0 / max(now - t0, 0.01)
                sys.stderr.write(
                    f"[wc-spool] sent={bytes_sent/1024:.1f}KB ({rate:.1f}KB/s) "
                    f"spooled_pkts={spool.packets_spooled} backlog={spool.backlog_bytes()/1024:.1f}KB "
                    f"fft_skipped={spool.fft_dropped} unread_bytes_dropped={spool.unread_bytes_dropped}\n"
                )
                sys.stderr.flush()
            if done:
                break
    except BrokenPipeError:
        args.keep_spool = True
        sys.stderr.write("[wc-spool] link closed; retained buffered records at " + args.spool_dir + "\n")
    finally:
        stop_ev.set()
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass
        pt.join(timeout=1)
        spool.close(keep_spool=args.keep_spool)
    return 1 if producer_errors or proc.returncode not in (0, -signal.SIGINT, -signal.SIGTERM) else 0


if __name__ == "__main__":
    raise SystemExit(main())
