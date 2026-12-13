"""Loopback-only synthetic appointment service with independent outbox processing."""
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import booking
import checkout

db = os.getenv('DB', '/tmp/visit.sqlite')


class Handler(BaseHTTPRequestHandler):
    def response(self, data, kind='application/json', code=200):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/health':
            self.response({'ok': True})
            return
        assets = {'/': ('index.html', 'text/html; charset=utf-8'), '/index.html': ('index.html', 'text/html; charset=utf-8'),
                  '/millwright.js': ('millwright.js', 'application/javascript')}
        if self.path not in assets or not Path(assets[self.path][0]).exists():
            return self.send_error(404)
        filename, kind = assets[self.path]
        self.response(Path(filename).read_bytes(), kind)

    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length', -1))
            if not 0 < size <= 4096 or self.headers.get_content_type() != 'application/json':
                raise ValueError
            data = json.loads(self.rfile.read(size))
            key = data['id']
            if not re.fullmatch('[a-z0-9-]{1,40}', key):
                raise ValueError
            if self.path == '/api/booking':
                self.response(booking.appointment(db, key, data['action'], data.get('slot', 0), data.get('generation')))
            elif self.path == '/api/checkout':
                ids = data['items']
                if not isinstance(ids, list) or not all(type(i) is int and 0 <= i < 256 for i in ids):
                    raise ValueError
                self.response({'result': checkout.checkout(db, key, ids)})
            else:
                self.send_error(404)
        except (TypeError, ValueError, KeyError):
            self.response({'error': 'invalid request or unavailable action'}, code=400)


def worker(stop):
    while not stop.wait(0.05):
        booking.drain(db)


if __name__ == '__main__':
    booking.init(db)
    checkout.init(db)
    stop = threading.Event()
    threading.Thread(target=worker, args=(stop,), daemon=True).start()
    with ThreadingHTTPServer(('127.0.0.1', int(os.getenv('PORT', 8080))), Handler) as server:
        try:
            server.serve_forever()
        finally:
            stop.set()
