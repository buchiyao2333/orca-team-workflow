"""Loopback-only independent durable HTTP target, using standard library only."""
from contextlib import closing
import argparse
import hashlib
import http.client
import json
import math
from pathlib import Path
import socket
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

class TargetError(RuntimeError):
    def __init__(self, code, message):
        self.code = self.exit_code = code
        super().__init__(message)

def connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.execute('PRAGMA journal_mode=DELETE')
    conn.execute('PRAGMA synchronous=EXTRA')
    return conn

def initialize(path):
    with closing(connect(path)) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY, version INTEGER NOT NULL);
        INSERT OR IGNORE INTO state VALUES(1,0);
        CREATE TABLE IF NOT EXISTS effects(key TEXT PRIMARY KEY, result TEXT NOT NULL);
        """)
        conn.commit()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, value):
        body = json.dumps(value, allow_nan=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        conn = connect(self.server.db_path)
        try:
            if url.path == '/state':
                self.reply(200, dict(version=conn.execute('SELECT version FROM state').fetchone()[0],
                                     effects=conn.execute('SELECT COUNT(*) FROM effects').fetchone()[0]))
            elif url.path == '/lookup':
                key = parse_qs(url.query).get('key', [''])[0]
                row = conn.execute('SELECT result FROM effects WHERE key=?', (key,)).fetchone()
                self.reply(200 if row else 404, json.loads(row[0]) if row else {'state': 'UNKNOWN', 'exit_code': 22})
            else:
                self.reply(404, {})
        finally:
            conn.close()

    def do_POST(self):
        if self.path != '/apply':
            return self.reply(404, {})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 1048576:
                raise ValueError('invalid body length')
            value = json.loads(self.rfile.read(length))
            key, version, deadline, payload = (value[k] for k in
                ('idempotency_key', 'expected_version', 'deadline_ts', 'payload'))
            if not isinstance(key, str) or not key or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
                raise ValueError('invalid key/deadline')
            encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=False, allow_nan=False)
            payload_sha = hashlib.sha256(encoded.encode('utf-8')).hexdigest()
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {'error': 'invalid request'})
        conn = connect(self.server.db_path)
        try:
            conn.execute('BEGIN IMMEDIATE')
            old = conn.execute('SELECT result FROM effects WHERE key=?', (key,)).fetchone()
            if old:
                result = json.loads(old[0])
                stored_sha = result.get('payload_sha')
                if stored_sha is None:
                    stored_payload = json.dumps(result['payload'], sort_keys=True, separators=(',', ':'),
                                                ensure_ascii=False, allow_nan=False)
                    stored_sha = hashlib.sha256(stored_payload.encode('utf-8')).hexdigest()
                if stored_sha != payload_sha:
                    result, status = {'state': 'REJECTED_NO_EFFECT', 'reason': 'idempotency_payload_conflict'}, 409
                else:
                    status = 200
            elif time.time() > deadline:
                result, status = {'state': 'REJECTED_NO_EFFECT', 'reason': 'deadline'}, 410
            else:
                current = conn.execute('SELECT version FROM state WHERE id=1').fetchone()[0]
                if str(version) != str(current):
                    result, status = {'state': 'REJECTED_NO_EFFECT', 'reason': 'version'}, 409
                else:
                    result, status = dict(state='CONFIRMED', idempotency_key=key,
                                          version=current + 1, payload=json.loads(encoded), payload_sha=payload_sha), 200
                    conn.execute('UPDATE state SET version=version+1 WHERE id=1')
                    conn.execute('INSERT INTO effects VALUES(?,?)', (key, json.dumps(result)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if status == 200 and value.get('drop_response') is True:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        self.reply(status, result)

def serve(db_path):
    initialize(db_path)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.db_path = str(db_path)
    print(json.dumps({'url': 'http://127.0.0.1:' + str(server.server_port)}), flush=True)
    server.serve_forever()

class HttpTargetClient:
    """UNKNOWN keeps the caller's reservation and slot; no implicit retry."""
    def __init__(self, url, timeout=5):
        parsed = urlsplit(url)
        if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port:
            raise ValueError('loopback HTTP URL required')
        self.port, self.timeout = parsed.port, timeout

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=self.timeout)
        try:
            conn.request(method, path, None if body is None else json.dumps(body, allow_nan=False),
                         {'Content-Type': 'application/json'})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        except (OSError, http.client.HTTPException):
            return 22, {'state': 'UNKNOWN', 'exit_code': 22, 'retain_reservation': True, 'retain_slot': True}
        finally:
            conn.close()

    def apply(self, **request):
        return self.request('POST', '/apply', request)

    def lookup(self, key):
        from urllib.parse import quote
        return self.request('GET', '/lookup?key=' + quote(key, safe=''))

    def state(self):
        return self.request('GET', '/state')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', type=Path, required=True)
    serve(parser.parse_args().db)
