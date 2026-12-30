"""Private Chromium DevTools pipe. No listening debugging socket."""
import json, os, subprocess, threading

class Pipe:
    def __init__(self, arguments, event=lambda value:None, diagnostics=None):
        self.event=event;self.sequence=0;self.pending={};self.guard=threading.Lock();self.write_guard=threading.Lock()
        child_read,parent_write=os.pipe();parent_read,child_write=os.pipe()
        # dup2 in a fresh interpreter avoids preexec_fn in a threaded GTK host.
        launcher='import fcntl,os,sys; r,w=map(int,sys.argv[1:3]); a=fcntl.fcntl(r,fcntl.F_DUPFD_CLOEXEC,10); b=fcntl.fcntl(w,fcntl.F_DUPFD_CLOEXEC,10); os.close(r); os.close(w); os.dup2(a,3,inheritable=True); os.dup2(b,4,inheritable=True); os.close(a); os.close(b); os.execv(sys.argv[3],sys.argv[3:])'
        self.process=subprocess.Popen(['/usr/bin/python3','-c',launcher,str(child_read),str(child_write),*arguments],pass_fds=(child_read,child_write),stdout=subprocess.DEVNULL,stderr=diagnostics or subprocess.DEVNULL)
        os.close(child_read);os.close(child_write);self.reader=parent_read;self.writer=parent_write
        self.thread=threading.Thread(target=self.read,daemon=True);self.thread.start()
    def read(self):
        buffer=b''
        try:
            while True:
                data=os.read(self.reader,65536)
                if not data:break
                buffer+=data
                if len(buffer)>16*1024*1024:raise ValueError('Oversized browser message')
                while b'\0' in buffer:
                    raw,buffer=buffer.split(b'\0',1)
                    if not raw:continue
                    message=json.loads(raw)
                    if 'id' in message:
                        with self.guard:item=self.pending.get(message['id'])
                        if item:item[1].append(message);item[0].set()
                    else:self.event(message)
        except (OSError,ValueError):pass
        finally:
            with self.guard:
                for signal,_ in self.pending.values():signal.set()
    def call(self,method,params=None,session=None,timeout=3):
        self.last_method=method
        with self.guard:
            self.sequence+=1;identity=self.sequence;signal=threading.Event();answer=[];self.pending[identity]=(signal,answer)
        message=dict(id=identity,method=method,params=params or {})
        if session:message['sessionId']=session
        try:
            payload=json.dumps(message,separators=(',',':')).encode()+b'\0'
            with self.write_guard:
                while payload:payload=payload[os.write(self.writer,payload):]
            if not signal.wait(timeout) or not answer:raise TimeoutError('Browser did not respond')
            result=answer[0]
            if 'error' in result:raise RuntimeError('Browser command failed: '+str(result['error'].get('code')))
            return result.get('result',{})
        finally:
            with self.guard:self.pending.pop(identity,None)
    def close(self):
        self.process.terminate()
        try:self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:self.process.kill();self.process.wait()
        for fd in (self.writer,self.reader):
            try:os.close(fd)
            except OSError:pass
