"""Root-directory file operations on the 16 MiB CONFIGFS FAT16 volume, in memory.

Scope is deliberately tiny: 8.3 names in the root directory, regular files only, no
long names, folders only told apart. That is all the card-file contract needs
(WC-SEED.TXT, WC-SETUP.TXT, wc-wifi.txt, WC-CONF.TXT, WC-PKGS.TAR) and it keeps the
writer small enough to port to JavaScript for the in-browser builder.

Reference: Microsoft FAT Specification (2005),
sections 3-6.
"""
import struct

SIZE = 16 * 1024 * 1024
DIR_ENTRY = 32
# A fixed timestamp keeps assembly reproducible: same inputs, same image bytes.
FIXED_DATE = ((2026 - 1980) << 9) | (1 << 5) | 1   # 2026-01-01
FIXED_TIME = 0


class FatError(ValueError):
    pass


def short_name(name):
    """'WC-CONF.TXT' -> b'WC-CONF TXT'. 8.3 only, all upper or all lower case.

    An all-lowercase name (the existing 'wc-wifi.txt' card file) is stored the way
    Windows NT and Linux vfat do: uppercase bytes plus the lowercase flags in byte 12."""
    upper = name.upper()
    if name not in (upper, name.lower()):
        raise FatError('mixed-case names need a long-name entry: ' + name)
    base, dot, ext = upper.partition('.')
    allowed = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_')
    if not (1 <= len(base) <= 8 and len(ext) <= 3 and set(base + ext) <= allowed and (dot or not ext)):
        raise FatError('name must be an 8.3 name: ' + name)
    return base.ljust(8).encode() + ext.ljust(3).encode()


def case_flags(name):
    return 0x18 if name != name.upper() else 0


class Volume:
    def __init__(self, image):
        if len(image) != SIZE or image[510:512] != b'\x55\xaa':
            raise FatError('a 16 MiB FAT volume is required')
        self.image = bytearray(image)
        g = self.image
        self.bps = struct.unpack_from('<H', g, 11)[0]
        self.spc = g[13]
        self.reserved = struct.unpack_from('<H', g, 14)[0]
        self.fats = g[16]
        self.roots = struct.unpack_from('<H', g, 17)[0]
        total16 = struct.unpack_from('<H', g, 19)[0]
        total32 = struct.unpack_from('<I', g, 32)[0]
        self.fat_sectors = struct.unpack_from('<H', g, 22)[0]
        if (self.bps != 512 or self.spc not in (1, 2, 4, 8, 16, 32, 64) or self.fats != 2
                or not 16 <= self.roots <= 4096 or self.roots % 16
                or bool(total16) == bool(total32) or (total16 or total32) * self.bps != SIZE):
            raise FatError('unsupported CONFIGFS FAT geometry')
        self.fat_start = self.reserved * self.bps
        self.fat_bytes = self.fat_sectors * self.bps
        self.root_start = self.fat_start + self.fats * self.fat_bytes
        self.data_start = self.root_start + self.roots * DIR_ENTRY
        self.cluster_bytes = self.spc * self.bps
        self.clusters = (SIZE - self.data_start) // self.cluster_bytes
        if not 4085 <= self.clusters < 65525 or (self.clusters + 2) * 2 > self.fat_bytes:
            raise FatError('CONFIGFS is not FAT16')
        if self._fat(0) != self._fat(1):
            raise FatError('CONFIGFS FAT copies differ')

    # FAT table -------------------------------------------------------------
    def _fat(self, copy):
        start = self.fat_start + copy * self.fat_bytes
        return bytes(self.image[start:start + self.fat_bytes])

    def _get(self, cluster):
        return struct.unpack_from('<H', self.image, self.fat_start + 2 * cluster)[0]

    def _set(self, cluster, value):
        for copy in range(self.fats):
            struct.pack_into('<H', self.image, self.fat_start + copy * self.fat_bytes + 2 * cluster, value)

    def _chain(self, first):
        chain = []
        cluster = first
        while 2 <= cluster < self.clusters + 2:
            if cluster in chain or len(chain) > self.clusters:
                raise FatError('FAT chain loops')
            chain.append(cluster)
            cluster = self._get(cluster)
        if cluster < 0xfff8:
            raise FatError('FAT chain does not end cleanly')
        return chain

    def _cluster_offset(self, cluster):
        return self.data_start + (cluster - 2) * self.cluster_bytes

    # Directory -------------------------------------------------------------
    def _entries(self):
        for index in range(self.roots):
            offset = self.root_start + index * DIR_ENTRY
            entry = self.image[offset:offset + DIR_ENTRY]
            if entry[0] == 0:
                return
            yield index, offset, bytes(entry)

    def names(self):
        """Visible root entries, including long-name and volume-label slots as raw names."""
        found = []
        for _, _, entry in self._entries():
            if entry[0] == 0xe5 or entry[11] == 0x0f or entry[11] & 0x08:
                continue
            base, ext = entry[:8].decode('ascii', 'replace').rstrip(), entry[8:11].decode('ascii', 'replace').rstrip()
            base = base.lower() if entry[12] & 0x08 else base
            ext = ext.lower() if entry[12] & 0x10 else ext
            found.append(base + ('.' + ext if ext else ''))
        return found

    def is_folder(self, name):
        entry = self._find(name)[1]
        return entry is not None and bool(entry[11] & 0x10)

    def _find(self, name):
        wanted = short_name(name)
        for index, offset, entry in self._entries():
            if entry[0] != 0xe5 and entry[11] != 0x0f and entry[:11] == wanted:
                return offset, entry
        return None, None

    def read(self, name):
        offset, entry = self._find(name)
        if entry is None:
            return None
        if entry[11] & 0x18:
            raise FatError(name + ' is not a regular file')
        size = struct.unpack_from('<I', entry, 28)[0]
        first = struct.unpack_from('<H', entry, 26)[0]
        if size == 0:
            return b''
        data = bytearray()
        for cluster in self._chain(first):
            start = self._cluster_offset(cluster)
            data += self.image[start:start + self.cluster_bytes]
        if len(data) < size:
            raise FatError(name + ' is shorter than its directory entry')
        return bytes(data[:size])

    def create(self, name, data):
        """Exclusive create; refuses to replace an existing file."""
        if self._find(name)[1] is not None:
            raise FatError(name + ' already exists on CONFIGFS')
        slot = None
        for index in range(self.roots):
            offset = self.root_start + index * DIR_ENTRY
            if self.image[offset] in (0x00, 0xe5):
                slot = offset
                break
        if slot is None:
            raise FatError('CONFIGFS root directory is full')
        need = (len(data) + self.cluster_bytes - 1) // self.cluster_bytes
        free = [c for c in range(2, self.clusters + 2) if self._get(c) == 0][:need]
        if len(free) < need:
            raise FatError('CONFIGFS has no room for ' + name)
        for i, cluster in enumerate(free):
            self._set(cluster, free[i + 1] if i + 1 < len(free) else 0xffff)
            start = self._cluster_offset(cluster)
            chunk = data[i * self.cluster_bytes:(i + 1) * self.cluster_bytes]
            self.image[start:start + self.cluster_bytes] = chunk.ljust(self.cluster_bytes, b'\x00')
        entry = bytearray(DIR_ENTRY)
        entry[:11] = short_name(name)
        entry[11] = 0x20  # archive
        entry[12] = case_flags(name)
        for field in (14, 22):   # create time, write time
            struct.pack_into('<H', entry, field, FIXED_TIME)
        for field in (16, 18, 24):   # create date, access date, write date
            struct.pack_into('<H', entry, field, FIXED_DATE)
        struct.pack_into('<H', entry, 26, free[0] if free else 0)
        struct.pack_into('<I', entry, 28, len(data))
        # Taking a 0x00 slot is safe because mkfs zeroes the whole root directory,
        # so the next slot still ends the listing.
        self.image[slot:slot + DIR_ENTRY] = entry
        return free

    def bytes(self):
        return bytes(self.image)

    def free_bytes(self):
        return sum(1 for c in range(2, self.clusters + 2) if self._get(c) == 0) * self.cluster_bytes
