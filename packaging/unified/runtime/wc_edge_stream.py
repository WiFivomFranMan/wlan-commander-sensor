#!/usr/bin/env python3
"""Sensor edge streamer (open wire protocol, zero app code).

Captures live Radiotap 802.11 frames from a monitor-mode interface (e.g. PCIe MT7925
mon0 across 2.4 / 5 / 6 GHz) directly via AF_PACKET, hops channels cleanly, and
emits either:
  --format pcap   : standard live-flushed Radiotap PCAP on stdout (standard Radiotap output)
  --format mux    : length-prefixed binary mux on stdout:
                    [magic "WC" 2B][type 1B: 1=Radiotap, 2=FFT, 3=Stats][len 4B LE][payload]
                    Radiotap payload: [ts_us u64 LE][freq_mhz u16 LE][raw_radiotap_frame...]
"""
import argparse
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

BAND_24_FREQS = [2412, 2437, 2462]
BAND_5_FREQS = [
    5180, 5200, 5220, 5240, 5260, 5280, 5300, 5320,
    5500, 5520, 5540, 5560, 5580, 5600, 5620, 5640,
    5660, 5680, 5700, 5720, 5745, 5765, 5785, 5805, 5825,
]
# 6 GHz PSC channels (every 80 MHz block has a PSC carrying beacons/FILS)
BAND_6_PSC_FREQS = [
    5975, 6055, 6135, 6215, 6295, 6375, 6455, 6535,
    6615, 6695, 6775, 6855, 6935, 7015, 7095,
]

stop_ev = threading.Event()

def on_sig(_sig, _frame):
    stop_ev.set()

def build_freq_list(bands_str: str):
    freqs = []
    parts = [b.strip() for b in bands_str.split(",") if b.strip()]
    if "2.4" in parts or "all" in parts:
        freqs.extend(BAND_24_FREQS)
    if "5" in parts or "all" in parts:
        freqs.extend(BAND_5_FREQS)
    if "6" in parts or "all" in parts:
        freqs.extend(BAND_6_PSC_FREQS)
    return freqs or BAND_24_FREQS

def hopper_thread(iface: str, freqs: list, dwell_s: float, state: dict):
    idx = 0
    while not stop_ev.is_set():
        freq = freqs[idx % len(freqs)]
        idx += 1
        # Park on each primary at 20 MHz; this is a monitor stream, not a wideband decoder.
        cmd = ["/usr/sbin/iw", "dev", iface, "set", "freq", str(freq), "20"]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode == 0:
            state["freq"] = freq
            state["hops"] += 1
        stop_ev.wait(dwell_s)

def main():
    ap = argparse.ArgumentParser(description="A7Z live 802.11 SSH edge streamer")
    ap.add_argument("--iface", default="mon0")
    ap.add_argument("--bands", default="2.4,5,6")
    ap.add_argument("--dwell-ms", type=int, default=110)
    ap.add_argument("--duration", type=float, default=0.0, help="0 = infinite")
    ap.add_argument("--mgmt-only", action="store_true", help="Forward only 802.11 management frames (lowest bandwidth)")
    ap.add_argument("--format", choices=["mux", "pcap"], default="mux")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    freqs = build_freq_list(args.bands)
    subprocess.run(["/usr/sbin/ip", "link", "set", args.iface, "up"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    sock.bind((args.iface, 0))
    sock.setblocking(False)

    state = {"freq": freqs[0], "hops": 0}
    ht = threading.Thread(target=hopper_thread, args=(args.iface, freqs, args.dwell_ms / 1000.0, state), daemon=True)
    ht.start()

    out = sys.stdout.buffer
    if args.format == "pcap":
        # Global PCAP header: DLT_IEEE802_11_RADIO = 127
        out.write(struct.pack("<IHHiIII", 0xa1b2c3d4, 2, 4, 0, 0, 65535, 127))
        out.flush()

    t0 = time.monotonic()
    last_stats = t0
    frames_sent = 0
    bytes_sent = 0

    try:
        while not stop_ev.is_set():
            if args.duration > 0 and (time.monotonic() - t0) >= args.duration:
                break
            r, _, _ = select.select([sock], [], [], 0.05)
            if r:
                while True:
                    try:
                        pkt = sock.recv(8192)
                    except BlockingIOError:
                        break
                    if len(pkt) < 12:
                        continue
                    rt_len = struct.unpack_from("<H", pkt, 2)[0]
                    if rt_len < 8 or rt_len + 2 > len(pkt):
                        continue
                    if args.mgmt_only:
                        fc0 = pkt[rt_len]
                        if ((fc0 >> 2) & 0x03) != 0:
                            continue
                    now = time.time()
                    if args.format == "pcap":
                        sec = int(now)
                        usec = int((now - sec) * 1_000_000)
                        rec = struct.pack("<IIII", sec, usec, len(pkt), len(pkt)) + pkt
                        out.write(rec)
                        bytes_sent += len(rec)
                    else:
                        ts_us = int(now * 1_000_000)
                        payload = struct.pack("<QH", ts_us, state["freq"]) + pkt
                        hdr = b"WC" + struct.pack("<BI", 1, len(payload))
                        out.write(hdr + payload)
                        bytes_sent += len(hdr) + len(payload)
                    frames_sent += 1
                out.flush()

            now_m = time.monotonic()
            if args.format == "mux" and (now_m - last_stats) >= 1.0:
                last_stats = now_m
                elapsed = max(now_m - t0, 0.001)
                sp = struct.pack("<QIII", frames_sent, state["hops"], state["freq"], int(bytes_sent / elapsed))
                out.write(b"WC" + struct.pack("<BI", 3, len(sp)) + sp)
                out.flush()
    except BrokenPipeError:
        pass
    finally:
        stop_ev.set()
        sock.close()

if __name__ == "__main__":
    main()
