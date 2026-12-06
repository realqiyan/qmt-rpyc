"""Keep replies in-flight until RPyC has written them to the socket."""
import time

from rpyc.core.protocol import Connection

_FLUSH_TIMEOUT_SECONDS = 5.0


class ManagedConnection(Connection):
    def _dispatch_request(self, seq, raw_args):
        gate = getattr(type(self._local_root), '_request_gate', None)
        if gate is None:
            return super()._dispatch_request(seq, raw_args)
        with gate.reply():
            result = super()._dispatch_request(seq, raw_args)
            # RPyC may enqueue a reply behind another sender. Wait for the
            # queue AND current write before releasing the maintenance lease,
            # but exit immediately if the connection closes or times out.
            deadline = time.monotonic() + _FLUSH_TIMEOUT_SECONDS
            while True:
                with self._sendlock:
                    if self._closed or not self._send_queue:
                        break
                if time.monotonic() >= deadline:
                    break
                time.sleep(.001)
            return result
