"""Bounded, thread-safe protocol evidence; snapshots never perform device IO."""
from collections import Counter, deque
from datetime import datetime
import copy
import threading
import time
import traceback


class DeviceTrace:
    def __init__(self, limit=256):
        self._lock = threading.Lock()
        self.frames = deque(maxlen=limit)
        self.events = deque(maxlen=128)
        self._brb03_poll_replies = deque(maxlen=128)
        self._brb03_cooling_changes = deque(maxlen=32)
        self._last_brb03_cooling = None
        self.errors = deque(maxlen=48)
        self.counts = Counter()
        self.total_frames = 0
        self.context = {}
        self._listeners = set()

    def subscribe(self, callback):
        with self._lock: self._listeners.add(callback)
        def unsubscribe():
            with self._lock: self._listeners.discard(callback)
        return unsubscribe

    def _publish(self, kind, row):
        with self._lock: listeners = tuple(self._listeners)
        for callback in listeners:
            try: callback(kind, row)
            except Exception: pass  # Evidence observers must not break device IO.

    def set_context(self, **context):
        with self._lock: self.context = dict(context)

    @staticmethod
    def stamp():
        return {'at': datetime.now().astimezone().isoformat(timespec='milliseconds'),
                'monotonic': round(time.monotonic(), 6)}

    def event(self, stage, **details):
        with self._lock:
            row = {**self.context, **self.stamp(), 'stage': stage, **details}
            command = row.get('command')
            if row.get('model') == 'BRB03' and stage == 'matched_reply' and command in ('0x07', '0x25'):
                # Keep routine replies from consuming the connection/control history.
                # In a separate budget, retain the first 0x25 and each payload change.
                if command == '0x25':
                    state = (row.get('session_id'), row.get('channel'), row.get('payload'))
                    if state != self._last_brb03_cooling:
                        self._brb03_cooling_changes.append(row)
                        self._last_brb03_cooling = state
                    else:
                        self._brb03_poll_replies.append(row)
                else:
                    self._brb03_poll_replies.append(row)
            else:
                self.events.append(row)
            self.counts['event:'+stage] += 1
        self._publish('event', row)

    def frame(self, direction, raw, layer='transport'):
        raw = bytes(raw)
        data = raw[1:] if raw[:2] == b'\0\xa5' else raw
        command = f'0x{data[2]:02X}' if len(data) >= 3 and data[0] in (0xA4, 0xA5) else None
        row = {**self.context, **self.stamp(), 'direction': direction, 'layer': layer, 'bytes': len(raw),
               'hex': raw[:512].hex(' '), 'truncated': len(raw)>512,
               'command': command, 'declared_length': data[1] if command else None}
        with self._lock:
            self.frames.append(row)
            self.total_frames += 1
            self.counts[direction+':frames'] += 1
            self.counts[direction+':'+layer+':records'] += 1
            self.counts[direction+':bytes'] += len(raw)
            if command: self.counts[direction+':'+command] += 1
        self._publish('frame', row)

    def error(self, stage, error, **details):
        row = {**self.context, **self.stamp(), 'stage': stage, 'type': type(error).__name__,
               'message': str(error), 'traceback': ''.join(traceback.format_exception(error))[-12000:],
               **details}
        with self._lock:
            self.errors.append(row)
            self.counts['error:'+stage] += 1
        self._publish('error', row)
        self.event('error', error_stage=stage, error_type=row['type'], message=row['message'])

    def snapshot(self):
        with self._lock:
            events = sorted((*self.events, *self._brb03_poll_replies, *self._brb03_cooling_changes),
                            key=lambda row: row['monotonic'])
            return copy.deepcopy({'frames': list(self.frames), 'events': events,
                                  'errors': list(self.errors), 'counts': dict(self.counts),
                                  'total_frames': self.total_frames,
                                  'discarded_frame_records': self.total_frames-len(self.frames),
                                  'frame_limit': self.frames.maxlen})


class TracedTransport:
    def __init__(self, transport, trace):
        self.transport, self.trace = transport, trace

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def _write(self, method, data, *args, **kwargs):
        self.trace.frame('tx', data)
        try: return getattr(self.transport, method)(data, *args, **kwargs)
        except Exception as error:
            if getattr(error, 'brb03_write_sent', None) is False:
                self.trace.event('tx_aborted', command=f'0x{data[2]:02X}', sent=False)
            self.trace.error('write', error)
            raise

    def write(self, data, *args, **kwargs):
        return self._write('write', data, *args, **kwargs)

    def write_exact(self, data, *args, **kwargs):
        return self._write('write_exact', data, *args, **kwargs)

    def _read(self, method, *args, **kwargs):
        try:
            raw = getattr(self.transport, method)(*args, **kwargs)
            if getattr(self.transport, 'traces_notifications', False):
                return raw
            if method == 'read_all':
                for frame in raw: self.trace.frame('rx', frame)
            else: self.trace.frame('rx', raw)
            return raw
        except Exception as error:
            # Routine empty reads are counted, not stored as alarming tracebacks.
            if ('timeout' in type(error).__name__.lower() or 'timed out' in str(error).lower()):
                with self.trace._lock: self.trace.counts['read_timeouts'] += 1
            else: self.trace.error('read', error)
            raise

    def read(self, *args, **kwargs): return self._read('read', *args, **kwargs)
    def read_all(self, *args, **kwargs): return self._read('read_all', *args, **kwargs)
    def read_exact(self, *args, **kwargs): return self._read('read_exact', *args, **kwargs)

    def close(self):
        try: return self.transport.close()
        except Exception as error:
            self.trace.error('close', error)
            raise
