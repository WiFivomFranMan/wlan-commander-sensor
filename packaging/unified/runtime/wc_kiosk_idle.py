"""X server input inactivity; API requests and rendering do not reset this clock."""
import ctypes as C

class Info(C.Structure):
    _fields_=[('window',C.c_ulong),('state',C.c_int),('kind',C.c_int),('til_or_since',C.c_ulong),('idle',C.c_ulong),('eventMask',C.c_ulong)]

class Idle:
    def __init__(self):
        self.x=C.CDLL('libX11.so.6');self.ss=C.CDLL('libXss.so.1')
        self.x.XOpenDisplay.argtypes=[C.c_char_p];self.x.XOpenDisplay.restype=C.c_void_p
        self.x.XDefaultRootWindow.argtypes=[C.c_void_p];self.x.XDefaultRootWindow.restype=C.c_ulong
        self.ss.XScreenSaverAllocInfo.restype=C.POINTER(Info)
        self.ss.XScreenSaverQueryInfo.argtypes=[C.c_void_p,C.c_ulong,C.POINTER(Info)]
        self.connection=self.x.XOpenDisplay(None)
        if not self.connection:raise RuntimeError('Display unavailable')
        self.root=self.x.XDefaultRootWindow(self.connection);self.info=self.ss.XScreenSaverAllocInfo()
    def seconds(self):
        if not self.ss.XScreenSaverQueryInfo(self.connection,self.root,self.info):raise RuntimeError('Input inactivity unavailable')
        return self.info.contents.idle/1000
