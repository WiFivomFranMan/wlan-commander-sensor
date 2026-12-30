"""Explicit, finite lab streaming endpoint. Run on the wired reference host.

No files are accepted, allocated to transfer size, or served from disk.
"""
import argparse
import ipaddress
import json
import socket
import time


def serve(bind, port, maximum, connections, seconds, client_network=None):
    address=ipaddress.ip_address(bind)
    if not 1<=maximum<=10*1024**3 or not 1<=connections<=100 or not 1<=seconds<=86400 or not 1024<=port<=65535:
        raise ValueError('Choose bounded transfer-server settings')
    allowed=ipaddress.ip_network(client_network) if client_network else None
    family=socket.AF_INET6 if address.version==6 else socket.AF_INET
    receipts=[];deadline=time.monotonic()+seconds;block=b'\0'*65536
    with socket.socket(family,socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);listener.bind((str(address),port));listener.listen(4)
        listener.settimeout(.5)
        while len(receipts)<connections and time.monotonic()<deadline:
            try:connection,peer=listener.accept()
            except socket.timeout:continue
            with connection:
                if allowed and ipaddress.ip_address(peer[0]) not in allowed:continue
                connection.settimeout(.5);header=bytearray()
                while not header.endswith(b'\n') and len(header)<80 and time.monotonic()<deadline:
                    try:chunk=connection.recv(1)
                    except socket.timeout:continue
                    if not chunk:break
                    header+=chunk
                try:
                    direction,count=header.decode('ascii').strip().split();count=int(count)
                    if direction not in ('UPLOAD','DOWNLOAD') or not 1<=count<=maximum:continue
                except (ValueError,UnicodeError):continue
                completed=0
                while completed<count and time.monotonic()<deadline:
                    try:
                        if direction=='DOWNLOAD':completed+=connection.send(block[:min(len(block),count-completed)])
                        else:
                            chunk=connection.recv(min(len(block),count-completed))
                            if not chunk:break
                            completed+=len(chunk)
                    except socket.timeout:continue
                    except (BrokenPipeError,ConnectionResetError):break
                receipt={'direction':direction.lower(),'requested_bytes':count,'application_bytes':completed,'complete':completed==count}
                receipts.append(receipt);print(json.dumps(receipt),flush=True)
    return receipts


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind',required=True);parser.add_argument('--port',type=int,default=19999)
    parser.add_argument('--max-bytes',type=int,default=10*1024**3);parser.add_argument('--connections',type=int,default=2)
    parser.add_argument('--seconds',type=int,default=900);parser.add_argument('--client-network')
    args=parser.parse_args();serve(args.bind,args.port,args.max_bytes,args.connections,args.seconds,args.client_network)


if __name__=='__main__':main()
