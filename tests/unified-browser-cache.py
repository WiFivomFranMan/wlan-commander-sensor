#!/usr/bin/env python3
"""Run as root on the Linux builder to exercise real ownership and setuid bits."""
from pathlib import Path
import hashlib,os,sys,tempfile,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging/unified/runtime'))
import wc_browser_cache as cache

@unittest.skipUnless(os.geteuid()==0,'Real root-owned sandbox fixture requires root')
class CacheIntegrity(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.root.chmod(0o755)
        self.sandbox=self.root/'chrome-sandbox';self.sandbox.write_bytes(b'sandbox fixture');self.sandbox.chmod(0o4755)
        self.files={'chrome-sandbox':dict(sha256=hashlib.sha256(self.sandbox.read_bytes()).hexdigest(),mode=0o4755)}
    def test_valid_root_owned_setuid_file(self):cache.verify(self.root,self.files)
    def test_changed_content_rejected(self):
        self.sandbox.write_bytes(b'changed')
        with self.assertRaises(ValueError):cache.verify(self.root,self.files)
    def test_missing_setuid_bit_rejected(self):
        self.sandbox.chmod(0o755)
        with self.assertRaises(ValueError):cache.verify(self.root,self.files)
    def test_foreign_owner_rejected(self):
        os.chown(self.sandbox,65534,65534)
        with self.assertRaises(ValueError):cache.verify(self.root,self.files)
    def test_symlink_rejected(self):
        self.sandbox.unlink();self.sandbox.symlink_to('/bin/true')
        with self.assertRaises(ValueError):cache.verify(self.root,self.files)
    def test_extra_file_rejected(self):
        (self.root/'unexpected').touch()
        with self.assertRaises(ValueError):cache.verify(self.root,self.files)
    def test_writable_parent_rejected(self):
        self.root.chmod(0o777)
        with self.assertRaises(ValueError):cache.verify(self.root,self.files)
if __name__=='__main__':unittest.main()
