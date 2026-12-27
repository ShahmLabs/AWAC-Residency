"""Loopback-only authenticated command transport. Deployment wiring deliberately absent."""
import json
from gateway_control import Control
from http.server import BaseHTTPRequestHandler, HTTPServer

class ControlServer(HTTPServer):
    def __init__(self, control, address=('127.0.0.1', 0)):
        self.control = control
        super().__init__(address, Handler)

class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(2)
    def log_message(self, *args): pass
    def reply(self, code, obj, signature=None):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(data)))
        if signature is not None: self.send_header('X-AWAC-Response', signature)
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path != '/challenge': return self.reply(404,{})
        self.reply(200,self.server.control.challenge())
    def do_POST(self):
        if self.path != '/command': return self.reply(404,{})
        try:
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[])) != 1:
                raise ValueError()
            n = int(self.headers['Content-Length'])
            if not 0 < n <= 4096: raise ValueError()
            obj = json.loads(self.rfile.read(n))
            if not isinstance(obj,dict) or set(obj) != {'message','signature'}: raise ValueError()
            result = self.server.control.execute(obj['message'],obj['signature'])
        except PermissionError: return self.reply(403,{'error':'denied'})
        except (ValueError, TypeError, KeyError, OSError): return self.reply(400,{'error':'invalid'})
        except RuntimeError: return self.reply(409,{'error':'conflict'})
        nonce = self.headers.get('X-AWAC-Nonce', '')
        signature = Control.sign(self.server.control.key, {'domain':'response-v1','nonce':nonce,'message':obj['message'],'result':result})
        self.reply(200,result,signature)
