"""Imita el webhook de Slack: muestra lo que recibe.

Si el mensaje contiene [404], [503] u otro código de error, responde con ese código.
"""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        text = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["text"]
        failure = re.search(r"\[([45]\d\d)\]", text)
        status = int(failure[1]) if failure else 200
        print(f"--- {status}\n{text}", flush=True)
        self.send_response(status)
        self.end_headers()
        self.wfile.write(b"simulated_error" if failure else b"ok")

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", 8080), Handler).serve_forever()
