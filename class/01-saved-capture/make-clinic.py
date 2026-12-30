#!/usr/bin/env python3
"""Writes clinic.pcap: a made-up 60-second Wi-Fi capture for the class.

Every name and address is invented. Nothing was recorded. The same run always gives the
same file. The right answers are in answers.md.
"""
import random, struct, sys, zlib
R = random.Random(27)
# Locally administered addresses that belong to no maker. Not 00:00:5e: some programs leave out
# every network whose address starts with 00:00.
def ap(n): return bytes([0x02, 0x00, 0x5e, 0x10, 0x00, n])
def sta(n): return bytes([0x02, 0x00, 0x5e, 0x20, 0x00, n])
A, B, C = ap(1), ap(2), ap(3)
GOOD, SAD, LOST = sta(1), sta(2), sta(3)
BC = b'\xff' * 6
F36, F3 = 5180, 2422
T0 = 1_800_000_000.0
out, seq = [], {}

def nseq(who):
    seq[who] = (seq.get(who, R.randrange(4096)) + 1) % 4096
    return seq[who] << 4
def radiotap(freq, dbm, rate):
    chan = 0x0140 if freq > 5000 else (0x00a0 if rate in (2, 4, 11, 22) else 0x00c0)
    # flags (FCS at end), rate, channel, signal, noise
    body = struct.pack('<BBHHbb', 0x10, rate, freq, chan, dbm, -95)
    return struct.pack('<BBHI', 0, 0, 8 + len(body), 0x6e) + body
def put(t, freq, dbm, rate, frame):
    out.append((t, radiotap(freq, dbm, rate) + frame + struct.pack('<I', zlib.crc32(frame) & 0xffffffff)))
def hdr(fc, a1, a2, a3, who, flags=0, dur=44, sq=None):
    return struct.pack('<BBH', fc, flags, dur) + a1 + a2 + a3 + struct.pack('<H', nseq(who) if sq is None else sq)
def ie(i, d): return bytes([i, len(d)]) + d
RSN = ie(48, bytes.fromhex('0100000fac040100000fac040100000fac020000'))
def ies(ssid, freq, rsn, rates, ap=True):
    x = ie(0, ssid) + ie(1, rates[:8])
    if ap and freq < 5000: x += ie(3, bytes([3]))
    if ap: x += ie(5, b'\x00\x01\x00\x00') + ie(7, b'US ' + (b'\x01\x0b\x1e' if freq < 5000 else b'\x24\x04\x17'))
    if len(rates) > 8: x += ie(50, rates[8:])
    if rsn: x += RSN
    x += ie(45, b'\x2c\x00\x03\xff\xff' + b'\x00' * 21)
    if ap: x += ie(61, bytes([36 if freq > 5000 else 3]) + b'\x00' * 21)
    return x
R5 = bytes([0x8c, 0x12, 0x98, 0x24, 0xb0, 0x48, 0x60, 0x6c])
R24 = bytes([0x82, 0x84, 0x8b, 0x96, 0x0c, 0x12, 0x18, 0x24, 0x30, 0x48, 0x60, 0x6c])
NET = {A: (b'WLPC-LAB-A', F36, True, R5, 12, -47), B: (b'WLPC-LAB-B', F3, True, R24, 2, -58), C: (b'WLPC-LAB-C', F36, False, R5, 12, -63)}
def cap(n): return 0x0431 if NET[n][2] else 0x0421
def beacon(t, n):
    s, f, rsn, rt, rate, p = NET[n]
    put(t, f, p + R.choice((-1, 0, 0, 1)), rate, hdr(0x80, BC, n, n, n, dur=0) + struct.pack('<QHH', int((t - T0) * 1e6), 100, cap(n)) + ies(s, f, rsn, rt))
def proberesp(t, n, to):
    s, f, rsn, rt, rate, p = NET[n]
    put(t, f, p, rate, hdr(0x50, to, n, n, n) + struct.pack('<QHH', int((t - T0) * 1e6), 100, cap(n)) + ies(s, f, rsn, rt))
def ack(t, f, to, dbm): put(t, f, dbm, 48 if f > 5000 else 4, struct.pack('<BBH', 0xd4, 0, 0) + to)
def join(t, sta, n, dbm):
    s, f, rsn, rt, rate, p = NET[n]
    put(t, f, dbm, rate, hdr(0x40, BC, sta, BC, sta, dur=0) + ies(s, f, False, rt, False)); proberesp(t + .002, n, sta); ack(t + .0025, f, n, dbm)
    put(t + .010, f, dbm, rate, hdr(0xb0, n, sta, n, sta) + struct.pack('<HHH', 0, 1, 0)); ack(t + .0103, f, sta, p)
    put(t + .012, f, p, rate, hdr(0xb0, sta, n, n, n) + struct.pack('<HHH', 0, 2, 0)); ack(t + .0123, f, n, dbm)
    put(t + .015, f, dbm, rate, hdr(0x00, n, sta, n, sta) + struct.pack('<HH', cap(n), 10) + ies(s, f, rsn, rt, False)); ack(t + .0153, f, sta, p)
    put(t + .018, f, p, rate, hdr(0x10, sta, n, n, n) + struct.pack('<HHH', cap(n), 0, 0xc001) + ie(1, rt[:8])); ack(t + .0183, f, n, dbm)
def eapol(t, sta, n, dbm, msg, replay, an, sn):
    f, p = NET[n][1], NET[n][5]
    info = {1: 0x008a, 2: 0x010a, 3: 0x13ca, 4: 0x030a}[msg]
    kd = {1: b'', 2: RSN, 3: bytes(R.randrange(256) for _ in range(56)), 4: b''}[msg]
    nonce = {1: an, 2: sn, 3: an, 4: b'\x00' * 32}[msg]
    mic = b'\x00' * 16 if msg == 1 else bytes(R.randrange(256) for _ in range(16))
    key = struct.pack('>BHHQ', 2, info, 16 if msg in (1, 3) else 0, replay) + nonce + b'\x00' * 32 + mic + struct.pack('>H', len(kd)) + kd
    body = b'\xaa\xaa\x03\x00\x00\x00\x88\x8e' + struct.pack('>BBH', 2, 3, len(key)) + key
    if msg in (1, 3): h = hdr(0x88, sta, n, n, n, flags=0x02) ; who, sig, to = n, p, n
    else: h = hdr(0x88, n, sta, n, sta, flags=0x01); who, sig, to = sta, dbm, sta
    put(t, f, sig, 12, h + b'\x06\x00' + body); ack(t + .0003, f, to, dbm if to == n else p)
def nonce(): return bytes(R.randrange(256) for _ in range(32))
def data(t, sta, n, dbm, up, retry_p, size, pn):
    """One data packet; sent again until it gets through."""
    f, p = NET[n][1], NET[n][5]
    src = sta if up else n; sq = nseq(('d', src, sta)); payload = struct.pack('<HBBI', pn & 0xffff, 0, 0x20, pn >> 16) + bytes(R.randrange(256) for _ in range(size))
    tries, retry = 0, False
    while True:
        rate = 108 if retry_p < .1 else (24 if not retry else 12)
        a = (n, sta, n) if up else (sta, n, n)
        put(t, f, dbm if up else p, rate, hdr(0x88, *a, src, flags=(0x41 if up else 0x42) | (0x08 if retry else 0), sq=sq) + b'\x00\x00' + payload)
        if R.random() >= retry_p or tries == 6: ack(t + .0004, f, src, p if up else dbm); return
        tries += 1; retry = True; t += .0011

for n, off in ((A, .011), (B, .037), (C, .071)):
    for i in range(585): beacon(T0 + off + i * .1024, n)
for sta, t, dbm in ((GOOD, 2.0, -52), (SAD, 4.0, -79)):
    join(T0 + t, sta, A, dbm); an, sn = nonce(), nonce()
    for m in (1, 2, 3, 4): eapol(T0 + t + .03 + m * .004, sta, A, dbm, m, 1 if m < 3 else 2, an, sn)
pn = 1
for i in range(400):
    data(T0 + 5 + i * .13, GOOD, A, -52 + R.choice((-1, 0, 1)), i % 3 == 0, .03, R.randrange(80, 260), pn); pn += 1
    data(T0 + 5.05 + i * .13, SAD, A, -79 + R.choice((-2, -1, 0, 1)), i % 3 == 0, .45, R.randrange(80, 260), pn); pn += 1
for k in range(3):                      # three attempts with a wrong password
    t = T0 + 12.015 + k * 14; join(t, LOST, A, -55); an = nonce()
    for j in range(4):
        eapol(t + .05 + j * 1.0, LOST, A, -55, 1, j + 1, an, b''); eapol(t + .056 + j * 1.0, LOST, A, -55, 2, j + 1, an, nonce())
    put(t + 4.05, F36, -47, 12, hdr(0xc0, LOST, A, A, A) + struct.pack('<H', 15)); ack(t + 4.0503, F36, A, -55)

out.sort(key=lambda x: x[0])
with open(sys.argv[1] if len(sys.argv) > 1 else 'clinic.pcap', 'wb') as f:
    f.write(struct.pack('<IHHiIII', 0xa1b2c3d4, 2, 4, 0, 0, 65535, 127))
    for t, d in out:
        s = int(t); f.write(struct.pack('<IIII', s, int((t - s) * 1e6), len(d), len(d)) + d)
print(len(out), 'packets')
