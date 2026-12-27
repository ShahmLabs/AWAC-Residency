"""Gateway runtime. Starts closed, with separate authenticated control listener."""
import argparse
import re
import threading
from pathlib import Path
from http.server import ThreadingHTTPServer
from gateway import Gateway, Handler, MAX_BODY
from gateway_control import Control
from control_http import ControlServer

class ProductionCandidate(Gateway):
    def __init__(self, gate, address=('0.0.0.0',11434), backend=('awac-backend',11434), *, native_relay):
        port, key = native_relay
        if (type(port) is not int or not 1 <= port <= 65535
                or not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}', key)):
            raise ValueError('Invalid native relay port or credential')
        self.slots=threading.BoundedSemaphore(16)
        self.max_body=MAX_BODY
        self.readonly_health=True
        self.gate=gate
        self.backend=backend
        self.timeout=30
        self.native_relay=native_relay
        ThreadingHTTPServer.__init__(self,address,Handler)

class Runtime:
    def __init__(self, key_path, data_address=('0.0.0.0',11434), control_address=('0.0.0.0',11435), backend=('awac-backend',11434), *, native_relay):
        key=Path(key_path).read_bytes()
        if native_relay[1] == key.hex():
            raise ValueError('Native relay requires a separate data credential')
        self.control=Control(key)
        self.data=ProductionCandidate(self.control.gate,data_address,backend,native_relay=native_relay)
        try:
            self.commands=ControlServer(self.control,control_address)
        except BaseException:
            self.data.server_close()
            raise
        self.threads=[]
    def start(self):
        if self.threads: raise RuntimeError('Already started')
        for server in (self.commands,self.data):
            t=threading.Thread(target=server.serve_forever,daemon=True)
            t.start()
            self.threads.append(t)
    def close(self):
        self.control.enabled=False
        for server in (self.commands,self.data):
            if self.threads: server.shutdown()
            server.server_close()
        for t in self.threads: t.join(5)
        self.threads=[]

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--native-port', required=True, type=int)
    parser.add_argument('--native-key-file', required=True, type=Path)
    args=parser.parse_args()
    relay=(args.native_port,args.native_key_file.read_text(encoding='ascii').strip())
    r=Runtime('/run/awac-key', native_relay=relay)
    r.start()
    try: r.threads[1].join()
    finally: r.close()
