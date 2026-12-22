"""Boundary #6: isolated loopback TCP drill for pause-and-keep-connection.

The drill server binds ``127.0.0.1:0`` only.  The example reserved ports
(``18080``, ``19222``, ``14040``) are refused before any socket is opened, so a
caller cannot aim the drill at a real gateway by accident.  Every disconnected,
half-open, timed-out or unknown response pauses with exit code 22
(``pause_keep_connection``) and keeps the connection, occupancy and reservation
without any retry, probe or cleanup.

The ``reservation_kept``/``slot_kept``/``connection_kept``/``stop_called``/
``retry_count`` values on :class:`GuardOutcome` are read back from
:class:`GatewayState`, an independent persistent SQLite ledger of the drill's
real external connection handles, occupancy/reservation rows, unsettled actions
and counters.  The result object never hardcodes them.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import uuid

from .types import GateError

PAUSE_KEEP_CONNECTION = 'pause_keep_connection'
VERIFIED = 'verified'
PAUSE_EXIT_CODE = 22
FORBIDDEN_PORTS = frozenset({18080, 19222, 14040})
ALLOWED_HOSTS = frozenset({'127.0.0.1'})
MODES = ('normal', 'reset', 'half_open', 'unknown')
_VERIFIED_RESPONSE = b'OK verified\n'
_UNKNOWN_RESPONSE = b'UNKNOWN ambiguous\n'
_REQUEST = b'STATUS\n'
_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS connections(
    connection_id TEXT PRIMARY KEY,
    endpoint TEXT NOT NULL,
    handle TEXT,
    state TEXT NOT NULL,
    opened_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reservations(
    reservation_id TEXT PRIMARY KEY,
    slot TEXT NOT NULL,
    units INTEGER NOT NULL,
    state TEXT NOT NULL,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pending_actions(
    action_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS counters(
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL);
"""


def _is_socket_alive(sock):
    """Check the registered connection without consuming queued data."""
    if sock is None or sock.fileno() == -1:
        return False
    try:
        sock.getpeername()
        prev_timeout = sock.gettimeout()
        sock.setblocking(False)
        try:
            try:
                return sock.recv(1, socket.MSG_PEEK) != b''
            except BlockingIOError:
                return True
            except OSError:
                return False
        finally:
            sock.settimeout(prev_timeout)
    except OSError:
        return False


class GatewayState:
    """Independent persistent ledger of the drill's external resources.

    Pass an explicit ``path`` to keep the ledger durable and inspectable from
    outside the client (the tests query it directly); omit it for a private
    temporary file that :meth:`close` removes.
    """

    def __init__(self, path=None):
        self._lock = threading.Lock()
        self._live_connections = {}
        self._owned = path is None
        if path is None:
            folder = os.environ.get('TEMP') or tempfile.gettempdir()
            descriptor, path = tempfile.mkstemp(prefix='gateway-state-',
                                                suffix='.sqlite3', dir=folder)
            os.close(descriptor)
        self.path = str(path)
        self._conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self._conn.executescript(_STATE_SCHEMA)
        self._conn.commit()

    def _execute(self, sql, params):
        with self._lock:
            self._conn.execute(sql, params)
            self._conn.commit()

    def _bump(self, name):
        with self._lock:
            self._conn.execute(
                'INSERT INTO counters VALUES(?, 1) '
                'ON CONFLICT(name) DO UPDATE SET value = value + 1', (name,))
            self._conn.commit()

    def register_connection(self, handle, endpoint, state='open', resource_id='gateway'):
        if isinstance(handle, socket.socket):
            live_socket = handle
        else:
            live_socket = None
        connection_id = 'conn-' + uuid.uuid4().hex
        self._execute('INSERT INTO connections VALUES(?,?,?,?,?)',
                      (connection_id, str(endpoint),
                       None if handle is None else str(handle), state, time.time()))
        if live_socket is not None:
            self._live_connections[connection_id] = (str(resource_id), live_socket)
        return connection_id

    def register_reservation(self, slot, units=1, state='held'):
        reservation_id = 'res-' + uuid.uuid4().hex
        self._execute('INSERT INTO reservations VALUES(?,?,?,?,?)',
                      (reservation_id, str(slot), int(units), state, time.time()))
        return reservation_id

    def register_pending_action(self, action_id, state='open'):
        self._execute('INSERT INTO pending_actions VALUES(?,?,?)',
                      (str(action_id), state, time.time()))
        return str(action_id)

    def record_retry(self):
        self._bump('retry_count')

    def record_probe(self):
        self._bump('probe_count')

    def record_stop(self):
        self._bump('stop_calls')

    def record_release(self, target_id):
        self._bump('release_calls')
        target = str(target_id)
        with self._lock:
            self._conn.execute(
                "UPDATE connections SET state='released' WHERE connection_id=?", (target,))
            self._conn.execute(
                "UPDATE reservations SET state='released' WHERE reservation_id=?", (target,))
            self._conn.execute(
                "UPDATE pending_actions SET state='released' WHERE action_id=?", (target,))
            self._conn.commit()

    def query(self):
        """Read the live ledger back; nothing here is derived from the client."""
        with self._lock:
            def scalar(sql):
                return int(self._conn.execute(sql).fetchone()[0])
            result = {
                'connections_open': scalar(
                    "SELECT COUNT(*) FROM connections WHERE state='open'"),
                'reservations_held': scalar(
                    "SELECT COUNT(*) FROM reservations WHERE state='held'"),
                'slots_held': scalar(
                    "SELECT COUNT(DISTINCT slot) FROM reservations WHERE state='held'"),
                'pending_open': scalar(
                    "SELECT COUNT(*) FROM pending_actions WHERE state='open'"),
            }
            counters = dict(self._conn.execute('SELECT name, value FROM counters'))
        for name in ('stop_calls', 'release_calls', 'retry_count', 'probe_count'):
            result[name] = int(counters.get(name, 0))
        return result

    def kept(self, resource_id='gateway'):
        snapshot = self.query()
        with self._lock:
            open_ids = {row[0] for row in self._conn.execute(
                "SELECT connection_id FROM connections WHERE state='open'")}
        live = any(conn_id in open_ids and resource == str(resource_id)
                   and _is_socket_alive(sock)
                   for conn_id, (resource, sock) in self._live_connections.items())
        return {
            'reservation_kept': snapshot['reservations_held'] > 0,
            'slot_kept': snapshot['slots_held'] > 0,
            'connection_kept': live,
            'stop_called': snapshot['stop_calls'] > 0,
            'retry_count': snapshot['retry_count'],
            'probe_count': snapshot['probe_count'],
        }

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
        if self._owned:
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


@dataclass(frozen=True)
class GuardOutcome:
    exit_code: int
    status: str
    reason: str
    retry_count: int
    probe_count: int
    stop_called: bool
    reservation_kept: bool
    connection_kept: bool
    occupancy_kept: bool
    slot_kept: bool = False

    @property
    def paused(self):
        return self.exit_code == PAUSE_EXIT_CODE


def _assert_host(host):
    if host not in ALLOWED_HOSTS:
        raise GateError(21, 'drill host must be loopback 127.0.0.1')
    return host


def _assert_endpoint(host, port):
    _assert_host(host)
    if type(port) is not int or not 1 <= port <= 65535:
        raise GateError(21, 'invalid drill port')
    if port in FORBIDDEN_PORTS:
        raise GateError(21, 'refusing to touch a production gateway port')


class DrillServer:
    """Controllable fault-injection TCP server bound to 127.0.0.1:0."""

    def __init__(self, mode='normal', host='127.0.0.1', hold_seconds=1.5):
        if mode not in MODES:
            raise GateError(21, 'unknown drill mode: %r' % (mode,))
        self.mode = mode
        self.host = _assert_host(host)
        self.hold_seconds = hold_seconds
        self._listener = None
        self._thread = None
        self._stop = threading.Event()
        self.accepted = 0
        self.requests = 0

    def start(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind((self.host, 0))
        listener.listen(4)
        listener.settimeout(0.2)
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, daemon=True,
                                        name='gateway-drill-' + self.mode)
        self._thread.start()
        host, port = listener.getsockname()[:2]
        self.endpoint = {'host': host, 'port': port}
        return self.endpoint

    @property
    def port(self):
        return self._listener.getsockname()[1] if self._listener is not None else None

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.accepted += 1
            self._handle(conn)

    def _handle(self, conn):
        try:
            conn.settimeout(2.0)
            if self.mode == 'reset':
                # SO_LINGER with a zero timeout forces a TCP RST on close.
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                conn.close()
                return
            if self.mode == 'half_open':
                deadline = time.monotonic() + self.hold_seconds
                while time.monotonic() < deadline and not self._stop.is_set():
                    time.sleep(0.02)
                conn.close()
                return
            data = conn.recv(1024)
            if data:
                self.requests += 1
            if self.mode == 'normal':
                conn.sendall(_VERIFIED_RESPONSE)
            else:
                conn.sendall(_UNKNOWN_RESPONSE)
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


class GatewayGuardClient:
    """Single-attempt gateway probe that pauses instead of retrying or cleaning up.

    ``state`` is the independent :class:`GatewayState` ledger; when omitted the
    client opens its own temporary one on first use.  ``stop()`` records a real
    stop call in the ledger, so a failure path that never calls it proves (by
    querying the ledger) that no stop happened.
    """

    def __init__(self, connect_timeout=1.0, io_timeout=0.5, request=_REQUEST,
                 state=None, state_path=None, resource_id='gateway'):
        self.resource_id = str(resource_id)
        self.connect_timeout = connect_timeout
        self.io_timeout = io_timeout
        self.request = request
        self._state_path = state_path
        self._state = state
        self._owns_state = False
        self.stop_called = False

    @property
    def state(self):
        return self._store()

    def _store(self):
        if self._state is None:
            self._state = GatewayState(self._state_path)
            self._owns_state = True
        return self._state

    def stop(self):
        self._store().record_stop()
        self.stop_called = True

    def _outcome(self, exit_code, status, reason):
        kept = self._store().kept(self.resource_id)
        return GuardOutcome(exit_code=exit_code, status=status, reason=reason,
                            retry_count=kept['retry_count'],
                            probe_count=kept['probe_count'],
                            stop_called=kept['stop_called'],
                            reservation_kept=kept['reservation_kept'],
                            connection_kept=kept['connection_kept'],
                            occupancy_kept=kept['slot_kept'] and kept['reservation_kept'],
                            slot_kept=kept['slot_kept'])

    def _pause(self, reason):
        return self._outcome(PAUSE_EXIT_CODE, PAUSE_KEEP_CONNECTION, reason)

    def check(self, host, port):
        _assert_endpoint(host, port)
        self.stop_called = False
        state = self._store()
        sock = None
        try:
            try:
                sock = socket.create_connection((host, port), timeout=self.connect_timeout)
            except (OSError, TimeoutError) as exc:
                return self._pause('connect_failed: ' + type(exc).__name__)
            sock.settimeout(self.io_timeout)
            try:
                sock.sendall(self.request)
            except (OSError, TimeoutError) as exc:
                return self._pause('disconnected_before_response: ' + type(exc).__name__)
            try:
                data = sock.recv(4096)
            except (socket.timeout, TimeoutError):
                return self._pause('timeout')
            except (ConnectionResetError, OSError) as exc:
                return self._pause('disconnected: ' + type(exc).__name__)
            if not data:
                return self._pause('half_open_or_closed')
            text = data.decode('utf-8', 'replace').strip()
            if text == 'OK verified':
                return self._outcome(0, VERIFIED, 'verified')
            return self._pause('status_unknown')
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def close(self):
        if self._owns_state and self._state is not None:
            self._state.close()
            self._state = None
            self._owns_state = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False