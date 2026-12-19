"""One cancellable sign-in worker. Consumers poll events on the UI thread."""

from queue import Queue
from threading import Event, Thread


class SignInRequest:
    def __init__(self, factory, finished=None):
        self.events = Queue()
        self._stop = Event()
        self._factory = factory
        self._finished = finished
        self._started = False

    def start(self):
        if self._started:
            return False
        self._started = True
        try:
            Thread(target=self._run, daemon=True).start()
        except RuntimeError:
            self.events.put(("error", None))
        return True

    def cancel(self):
        self._stop.set()

    def _run(self):
        try:
            flow = self._factory()
            if self._stop.is_set():
                return
            code = flow.start()
            if self._stop.is_set():
                return
            self.events.put(("code", code))
            while not self._stop.wait(0.25):
                token = flow.poll()
                if self._stop.is_set():
                    return
                if token is not None:
                    self.events.put(("connected", token))
                    return
        except Exception:  # noqa: BLE001 - otherwise the screen waits indefinitely on a failed worker.
            if not self._stop.is_set():
                self.events.put(("error", None))
        finally:
            if self._finished is not None:
                self._finished()
