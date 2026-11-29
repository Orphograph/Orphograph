"""Remote MCP adapter for ChatGPT. Run behind HTTPS.
No local filesystem tools, credentials, raw user content or payment execution.
"""
import json
import re
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://orphograph.com"
TOOLS = [
    {"name":"orphograph_anchor_hash","description":"Create a public timestamp receipt for a precomputed SHA-256 digest using free quota only. Ask the user before calling. No automatic payment.","inputSchema":{"type":"object","properties":{"sha256":{"type":"string","pattern":"^[a-f0-9]{64}$"},"confirmed":{"type":"boolean","const":True}},"required":["sha256","confirmed"],"additionalProperties":False},"annotations":{"readOnlyHint":False,"destructiveHint":False,"idempotentHint":False,"openWorldHint":True}},
    {"name": "orphograph_verify_receipt", "description": "Read the office receipt record; not independent Bitcoin verification.", "inputSchema": {"type":"object","properties":{"receipt_id":{"type":"string","pattern":"^[A-Za-z0-9_-]{1,128}$"}},"required":["receipt_id"],"additionalProperties":False}, "annotations":{"readOnlyHint":True,"openWorldHint":True}},
    {"name": "orphograph_agent_rates", "description":"Read currently configured agent pricing; no payment is made.", "inputSchema":{"type":"object","properties":{},"additionalProperties":False},"annotations":{"readOnlyHint":True,"openWorldHint":True}}
]
VERSIONS = {"2025-03-26","2025-06-18","2025-11-25"}

def upstream(path, payload=None):
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data=None if payload is None else json.dumps(payload).encode(), headers={"Content-Type":"application/json"}), timeout=10) as response:
        raw = response.read(1048577)
        if len(raw)>1048576:
            raise ValueError("response too large")
        return json.loads(raw)

def dispatch(msg):
    if not isinstance(msg,dict) or msg.get("jsonrpc")!="2.0":
        return {"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Invalid request"}}
    if "id" not in msg:
        return None
    out={"jsonrpc":"2.0","id":msg["id"]}
    method=msg.get("method")
    params=msg.get("params",{})
    try:
        if not isinstance(params,dict):
            raise ValueError()
        if method=="initialize":
            version=params.get("protocolVersion")
            result={"protocolVersion":version if version in VERSIONS else "2025-06-18","capabilities":{"tools":{}},"serverInfo":{"name":"Orphograph","version":"0.1.0"}}
        elif method=="ping":
            result={}
        elif method=="tools/list":
            result={"tools":TOOLS}
        elif method=="tools/call":
            name=params.get("name")
            args=params.get("arguments",{})
            if not isinstance(args,dict):
                raise ValueError()
            if name=="orphograph_anchor_hash":
                digest=args.get("sha256")
                if set(args)!={"sha256","confirmed"} or args.get("confirmed") is not True or not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest):
                    raise ValueError()
                data=upstream("/api/anchor", {"hash_hex":digest})
            elif name=="orphograph_verify_receipt":
                rid=args.get("receipt_id")
                if set(args)!={"receipt_id"} or not isinstance(rid,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",rid):
                    raise ValueError()
                data=upstream("/api/verify/"+rid)
            elif name=="orphograph_agent_rates" and not args:
                data=upstream("/api/config").get("agent_pricing")
                if data is None:
                    raise RuntimeError()
            else:
                raise ValueError()
            result={"content":[{"type":"text","text":json.dumps(data)}],"isError":False}
        else:
            return {**out,"error":{"code":-32601,"message":"Method not found"}}
        return {**out,"result":result}
    except ValueError:
        return {**out,"error":{"code":-32602,"message":"Invalid parameters"}}
    except Exception:
        return {**out,"error":{"code":-32603,"message":"Upstream unavailable"}}

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_error(405)
    def do_POST(self):
        if self.path!="/mcp":
            self.send_error(404); return
        if self.headers.get("Origin") not in (None,"https://chatgpt.com","https://chat.openai.com"):
            self.send_error(403); return
        if self.headers.get_content_type()!="application/json":
            self.send_error(415); return
        try:
            size=int(self.headers.get("Content-Length","0"))
            if not 0<size<=65536:
                raise ValueError()
            self.connection.settimeout(10)
            msg=json.loads(self.rfile.read(size))
        except (ValueError,OSError):
            self.send_error(400); return
        result=dispatch(msg)
        if result is None:
            self.send_response(202); self.end_headers(); return
        body=json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.end_headers()
        self.wfile.write(body)

if __name__=="__main__":
    ThreadingHTTPServer(("127.0.0.1",8765),Handler).serve_forever()
