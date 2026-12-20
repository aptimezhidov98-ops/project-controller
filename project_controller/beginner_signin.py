"""One cancellable sign-in worker. Consumers poll events on the UI thread."""

import webbrowser
from collections.abc import Callable
from functools import partial
from queue import Empty, Queue
from threading import Event, Thread
from typing import Literal, Protocol

SignInEvent = (tuple[Literal['code'], tuple[str, str]] | tuple[Literal['connected'], str]
               | tuple[Literal['error'], None])


class SignInFlow(Protocol):
    def start(self) -> tuple[str, str]: ...

    def poll(self) -> str | None: ...


class SignInRequest:
    def __init__(self, factory: Callable[[], SignInFlow], finished: Callable[[], None] | None = None):
        self.events: Queue[SignInEvent] = Queue()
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


class SignInController:
    """Own connection state on the UI thread, not in the authorization worker."""

    def __init__(self, new_request: Callable[[], SignInRequest],
                 later: Callable[[Callable[[], None]], None],
                 render: Callable[[str, str], None], refresh: Callable[[], None],
                 open_page: Callable[[str], object] = webbrowser.open):
        self._new_request = new_request
        self._later = later
        self._render = render
        self._refresh = refresh
        self._open_page = open_page
        self._request: SignInRequest | None = None
        self.token: str | None = None

    @property
    def in_progress(self) -> bool:
        return self._request is not None

    def toggle(self, *, check_running: bool) -> None:
        if check_running:
            return
        if self.in_progress or self.token is not None:
            self.clear()
            return
        current = self._new_request()
        self._request = current
        self._render("Запрашиваю код на GitHub", "Отменить вход")
        current.start()
        self._refresh()
        self._later(partial(self.poll, current))

    def clear(self) -> None:
        if self._request is not None:
            self._request.cancel()
            self._request = None
        self.token = None
        self._render("Проверка без входа", "Подключить GitHub")
        self._refresh()

    def expire(self) -> None:
        self.token = None
        self._render("Подключение истекло", "Подключить GitHub")

    def poll(self, current: SignInRequest) -> None:
        if self._request is not current:
            return
        try:
            event = current.events.get_nowait()
        except Empty:
            self._later(partial(self.poll, current))
            return
        if event[0] == "code":
            code, page = event[1]
            self._render(f"Введи код {code} на github.com/login/device", "Отменить вход")
            try:
                self._open_page(page)
            except (OSError, webbrowser.Error):
                pass  # The displayed official address can also be opened manually.
            self._later(partial(self.poll, current))
        elif event[0] == "connected":
            self._request = None
            self.token = event[1]
            self._render("GitHub подключён · только чтение", "Отключить GitHub")
            self._refresh()
        else:
            self.clear()
            self._render("Не удалось подключиться. Попробуй снова или проверь без входа.",
                         "Подключить GitHub")
