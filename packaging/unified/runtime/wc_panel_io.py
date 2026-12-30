"""The verified CUQI framebuffer and ADS7846 contact reader; never read keyboard events."""
from pathlib import Path
import array, fcntl, os, select, struct, time
from wc_display_profiles import profile as panel_profile, PI

class Framebuffer:
    def __init__(self, profile=PI):
        self.panel=panel_profile(profile)
        if Path('/sys/class/graphics/fb0/name').read_text().strip()!=self.panel['framebuffer']:raise ValueError('Unexpected framebuffer owner')
        self.fd=os.open('/dev/fb0',os.O_RDWR);v=bytearray(160);fcntl.ioctl(self.fd,0x4600,v,True)
        x,y,xv,yv,xo,yo,bpp=struct.unpack_from('7I',v)
        self.width,self.height=self.panel['size']
        if (x,y,bpp,xo,yo)!=(self.width,self.height,16,0,0):raise ValueError('Unexpected framebuffer geometry')
        self.channels=[struct.unpack_from('3I',v,off) for off in (32,44,56)]
        masks=[((1<<length)-1)<<off for off,length,_ in self.channels]
        if any(msb or not 1<=length<=8 or off+length>16 for off,length,msb in self.channels) or sum(masks)!=65535 or any(a&b for i,a in enumerate(masks) for b in masks[i+1:]):raise ValueError('Unsupported pixel format')
        self.stride=int(Path('/sys/class/graphics/fb0/stride').read_text())
        if not self.width*2<=self.stride<=4096:raise ValueError('Unsafe framebuffer stride')
    def draw(self,image):
        if image.size!=self.panel['size']:raise ValueError('Wrong image dimensions')
        pixels=image.convert('RGB').load();data=bytearray(self.stride*self.height)
        for row in range(self.height):
            values=array.array('H',[sum((pixels[col,row][ch]>>(8-length))<<off for ch,(off,length,_) in enumerate(self.channels)) for col in range(self.width)])
            data[row*self.stride:row*self.stride+self.width*2]=values.tobytes()
        os.lseek(self.fd,0,os.SEEK_SET)
        if os.write(self.fd,data)!=len(data):raise OSError('Incomplete framebuffer write')
    def close(self):os.close(self.fd)

class Touch:
    def __init__(self, profile=PI):
        self.panel=panel_profile(profile)
        nodes=[p for p in Path('/sys/class/input').glob('event*') if (p/'device/name').read_text().strip()==self.panel['touch'] and self.panel['bus'] in str((p/'device').resolve())]
        if len(nodes)!=1:raise ValueError('Expected one matching touch device')
        self.path='/dev/input/'+nodes[0].name;self.fd=os.open(self.path,os.O_RDONLY|os.O_NONBLOCK)
        for code in (0,1):
            data=bytearray(24);fcntl.ioctl(self.fd,0x80184540+code,data,True)
            _,minimum,maximum,*_=struct.unpack('6i',data)
            if (minimum,maximum)!=(0,self.panel['axes'][code]):raise ValueError('Unexpected touch range')
        self.pending=b'';self.state={};self.contact=None;self.pressed=False;self.event=struct.Struct('llHHi')
    def next_contact(self,timeout=60):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            ready,_,_=select.select([self.fd],[],[],max(0,end-time.monotonic()))
            if not ready:return None
            self.pending+=os.read(self.fd,4096)
            while len(self.pending)>=self.event.size:
                sec,usec,kind,code,value=self.event.unpack(self.pending[:self.event.size]);self.pending=self.pending[self.event.size:]
                if kind==0 and code==3:raise OSError('Touch input overrun; repeat calibration')
                if kind==3 and code in (0,1,24):self.state[{0:'x',1:'y',24:'pressure'}[code]]=value
                elif kind==1 and code==330:self.pressed=bool(value)
                if kind==0 and code==0:
                    if self.pressed and 'x' in self.state and 'y' in self.state:
                        if self.contact is None:self.contact=dict(start=[sec,usec],samples=[])
                        self.contact['samples'].append(dict(self.state))
                    elif not self.pressed and self.contact is not None:
                        contact=self.contact;contact['end']=[sec,usec];self.contact=None
                        if len(contact['samples'])>=(1 if profile_is_capacitive(self.panel) else 3):return contact
        return None
    def close(self):os.close(self.fd)


def profile_is_capacitive(panel):
    return panel['profile'] != PI
