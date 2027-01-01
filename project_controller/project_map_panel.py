"""One cancellable map operation in the ordinary local chat workspace."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import closing
from functools import partial
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING

from . import workspace_map as maps
from .dependency_metadata import PROFILES
from .dependency_run import AnalysisUpdate, _reason
from .dependency_session import MapUpdate

if TYPE_CHECKING:
    from tkinter.ttk import Label

    from .project_workspace import ProjectWorkspace

_TERMINAL = {"complete", "recovered", "recovered_stale", "cancelled", "stopped"}
_STAGES = {
    "inventory": "Читаю список Git", "analysis": "Разбираю файлы",
    "build": "Собираю связи", "publish": "Проверяю и сохраняю карту",
    "complete": "Завершено", "recovered": "Завершено: сохранение восстановлено",
    "recovered_stale": "Восстановлена историческая карта", "cancelled": "Отменено",
    "stopped": "Остановлено",
}
_REASONS = {
    "head_changed": "Версия Git изменилась; начните новую карту.",
    "no_resume": "Нет сохранённого незавершённого разбора.",
    "resume_available": "Есть сохранённая работа. Нажмите «Продолжить».",
    "disk_full": "Недостаточно места на диске.",
    "session_busy": "Карта этого проекта уже занята.",
    "resource_limit": "Достигнут лимит ресурсов одного запуска.",
    "publication_unconfirmed": "Сохранение не подтверждено; проверьте состояние или продолжите.",
    "atomic_publication_unavailable": "Безопасное атомарное сохранение на этом диске недоступно.",
    "receipt_unconfirmed": "Контрольная точка не подтверждена.",
    "selection_unconfirmed": "Выбор текущей карты не подтверждён.",
    "historical_selection": "Карта относится к прежней версии Git.",
    "no_progress": "Разбор не продвигается.",
    "unconfirmed_input": "Входные данные или папка карты не подтверждены.",
    "git_unconfirmed": "Состояние Git не подтверждено.",
    "git_timeout": "Операция Git не уложилась в срок.",
    "step_timeout": "Истекло время отдельной операции.",
    "memory_pressure": "Недостаточно памяти для разбора.",
    "source_unavailable": "Закреплённый исходник недоступен.",
    "io_failure": "Ошибка чтения или записи.",
    "temporary_io": "Временная ошибка чтения или записи.",
    "cancelled": "Запрошена остановка.",
    "retained_predecessor": "Сохранена предыдущая проверенная карта.",
    "current": "Точная версия Git подтверждена при чтении.",
    "filtered_path": "исключённый путь", "unsupported_source": "неподдерживаемый тип",
    "source_size_limit": "размер файла превышен", "source_too_complex": "предел разбора",
    "parser_unavailable": "безопасный изолированный разбор недоступен",
    "parser_timeout": "время разбора истекло", "parser_memory_limit": "предел памяти разбора",
    "unparseable_source": "исходник не разобран", "function_limit": "часть определений пропущена",
    "read_unavailable_or_size_limit": "чтение или размер не подтверждены",
}
_STATUS_NAMES = {"parsed": "Разобрано", "unparsed": "Не разобрано", "unreadable": "Не прочитано",
                 "unsupported": "Не поддерживается"}
_MODES = {"compact": "Обычная · 4096", "broad": "Расширенная · 6144", "large": "Большие файлы · 65536"}
_NOTE = "Это статическое наблюдение: оно не доказывает отсутствие связей, не разрешает запуск и не является ответом ИИ."


def _reason_text(reason: str) -> str:
    return _REASONS.get(reason, reason)


def _counts(items: tuple[tuple[str, int], ...]) -> str:
    return " · ".join(f"{_STATUS_NAMES.get(key, _reason_text(key))}: {count}" for key, count in items)


def _map_header(graph: maps.GraphSummary) -> str:
    actuality = "Текущая карта" if graph.current else "Историческая карта"
    if graph.freshness_reason == "selection_unconfirmed":
        actuality = "Сохранённая карта (актуальность не подтверждена)"
    return f"{actuality} · Git {graph.pin.inventory.commit} · {_reason_text(graph.freshness_reason)}"


def _graph_summary(graph: maps.GraphSummary) -> str:
    counts = dict(graph.counts)
    lines = [_map_header(graph), _counts(graph.file_statuses),
             (f"Разобрано с замечаниями: {graph.parsed_with_issues}; "
             f"файлов с неопределённостью: {counts.get('uncertain_files', 0)}"),
             f"Связей: {counts.get('edges', 0)}; кандидатов: {counts.get('candidates', 0)}"]
    if graph.reasons:
        lines.append("Причины неполноты: " + _counts(graph.reasons))
    if graph.issue_examples:
        lines.append(f"Примеры файлов с замечаниями: {len(graph.issue_examples)} из {counts.get('uncertain_files', 0)}.")
        lines.extend(path + ": " + ", ".join(map(_reason_text, reasons)) for path, reasons in graph.issue_examples)
    return "\n".join(lines)


def _inspection_text(inspection: maps.MapInspection) -> str:
    lines = []
    if inspection.checkpoint is not None:
        kind = "завершённая" if inspection.checkpoint_complete else "промежуточная"
        lines.append(f"Записанная точка ({kind}): {inspection.checkpoint} файлов; "
                     "проверяется при продолжении.")
        if inspection.work_commit != inspection.current_head:
            lines.append("Актуальность точки не подтверждена. Сверьте версию Git.")
    if inspection.pending:
        lines.append("Сохранение требует восстановления. Нажмите «Продолжить».")
    if inspection.current_head:
        lines.append("HEAD при проверке: " + inspection.current_head)
    lines.append(_graph_summary(inspection.graph) if inspection.graph else "Нет подтверждённой сохранённой карты.")
    return "\n".join(lines)


def _analysis_lines(analysis: AnalysisUpdate) -> list[str]:
    lines = []
    if analysis.counts:
        lines.append(_counts(analysis.counts))
    if analysis.total is not None:
        lines.append(f"Всего записей Python в Git: {analysis.total}")
    if analysis.parsed_with_issues is not None:
        lines.append(f"Разобрано с замечаниями: {analysis.parsed_with_issues}")
    if analysis.skipped:
        lines.append("Причины пропусков: " + _counts(analysis.skipped))
    if analysis.reuse_warning:
        lines.append("Повторное использование: " + _reason_text(analysis.reuse_warning))
    if analysis.status == "retrying":
        lines.append("Повтор ограниченной операции.")
    return lines


def _progress_text(update: MapUpdate, intent: str | None) -> str:
    stage = "Пауза" if update.stage == "cancelled" and intent == "pause" else _STAGES.get(update.stage, update.stage)
    lines = [stage]
    if update.inventory is not None:
        lines.append("Git: " + update.inventory.commit)
    if update.checkpoint is not None:
        lines.append(f"Просмотрено: {update.checkpoint.next_file} (сохранённая точка)")
    if update.analysis is not None:
        lines.extend(_analysis_lines(update.analysis))
    if update.graph_counts:
        counts = dict(update.graph_counts)
        lines.append(f"Связей: {counts.get('edges', 0)}; кандидатов: {counts.get('candidates', 0)}; "
                     f"файлов с неопределённостью: {counts.get('uncertain_files', 0)}.")
    if update.reason:
        lines.append(_reason_text(update.reason))
    if update.last_good is not None:
        lines.append("Последняя ранее подтверждённая карта: Git " + update.last_good.inventory.commit)
    if update.predecessor_warning:
        lines.append("Предыдущая карта требует проверки: " + _reason_text(update.predecessor_warning))
    return "\n".join(lines)


def _format_row(row: maps.LinkRow) -> str:
    source = f"{row.source_path}:{row.source_span[0]} {row.source_name}"
    target = row.target_path + (f":{row.target_span[0]}" if row.target_span else "")
    return f"{source} → {target} {row.target_name} ({row.kind})"


def _sample(title: str, rows: tuple[maps.LinkRow, ...], total: int, limit: int, offset: int) -> list[str]:
    shown = rows[:limit]
    text = f"{title}: {total}; показано {len(shown)}."
    if offset or len(shown) < total:
        text += f" Смещение {offset}; на странице {len(rows)}; после неё {total-offset-len(rows)}."
    return [text, *(_format_row(row) for row in shown)]


def _link_text(result: maps.LinkResult, *, detail: bool = False) -> str:
    if result.graph is None:
        return "Нет подтверждённой сохранённой карты. Сначала постройте её.\n" + _NOTE
    selection = {"recorded": "Найдено в карте", "file_not_recorded": "Файл не записан в карте",
                 "symbol_not_recorded": "Функция не записана в карте", "file_unparsed": "Файл не разобран"}
    lines = [_map_header(result.graph), f"{result.path} · {result.symbol}: {selection[result.selection]}."]
    if result.definition:
        lines.append(f"Строки определения: {result.definition[0]}–{result.definition[1]}.")
    if result.file_issues:
        lines.append("Причины неопределённости: " + ", ".join(map(_reason_text, result.file_issues)))
    lines += _sample("Прямые статические связи", result.direct, result.direct_total, 24 if detail else 4, result.offsets[0])
    lines += _sample("Ссылки из тестов (не результаты тестирования)", result.tests, result.test_total, 12 if detail else 3, result.offsets[1])
    lines += _sample("Неподтверждённый контекст модуля", result.candidates, result.candidate_total, 8 if detail else 0, result.offsets[2])
    if result.proof_status is not None:
        lines.append("Проверка привязки имени в сохранённой версии: " + result.proof_status)
        lines.append("Проверен только снимок Git, не рабочие изменения и не выполнение.")
        shown = result.refuted if detail else result.refuted[:4]
        lines.append(f"Опровергнуто для выбранной функции: {len(result.refuted)}; показано {len(shown)}.")
        for site in shown:
            lines.append(f'{site.source["name"]}, строка {site.span[0]}: вместо {site.original["name"]} '
                         f'Python ищет {site.replacement["name"]} внутри этого класса. Это не наблюдение исполнения.')
    lines.append(_NOTE)
    return "\n".join(lines)


class _Failure:
    def __init__(self, reason: str) -> None:
        self.reason = reason


_Result = MapUpdate | maps.MapInspection | maps.LinkResult | _Failure
_Work = Callable[[Event, Callable[[_Result], None]], None]


class _Job:
    """One bounded latest-result mailbox; the worker never touches Tk."""

    def __init__(self, scope: maps.MapScope, generation: int, work: _Work) -> None:
        self.scope, self.generation, self.cancel = scope, generation, Event()
        self.intent: str | None = None
        self._lock = Lock()
        self._latest: _Result | None = None
        self.thread = Thread(target=self._run, args=(work,), daemon=False)
        self.deferred: Callable[[], None] | None = None
        self.closing = False

    def send(self, value: _Result) -> None:
        with self._lock:
            self._latest = value

    def take(self, *, progress_only: bool = False) -> _Result | None:
        with self._lock:
            latest = self._latest
            if progress_only and not (isinstance(latest, MapUpdate) and latest.stage not in _TERMINAL):
                return None
            self._latest = None
        return latest

    def _run(self, work: _Work) -> None:
        try:
            work(self.cancel, self.send)
        except CancelledError:
            self.send(_Failure("cancelled"))
        except Exception as error:  # noqa: BLE001 - do not disclose raw storage errors to chat.
            self.send(_Failure(_reason(error)))


def _build(scope: maps.MapScope, policy: maps.AnalysisPolicy, budget: int, resume: bool,
           cancel: Event, send: Callable[[_Result], None]) -> None:
    with closing(maps.run_map(scope, policy=policy, byte_budget=budget, cancel=cancel, resume=resume)) as updates:
        terminal = False
        for update in updates:
            terminal = update.stage in _TERMINAL
            send(update)
        if not terminal:
            send(_Failure("unconfirmed_input"))


def _read(work: Callable[[Event], maps.MapInspection | maps.LinkResult], cancel: Event,
          send: Callable[[_Result], None]) -> None:
    result = work(cancel)
    if cancel.is_set():
        raise CancelledError
    send(result)


class ProjectMapPanel:
    """The existing chat surface, sharing its single-operation and close guard."""

    def __init__(self, tk, ttk, parent, host: ProjectWorkspace) -> None:
        self.host = host
        self.policy, self.byte_budget = maps.POLICY, maps.GRAPH_BUDGET
        self.scope: maps.MapScope | None = None
        self.generation = 0
        self.job: _Job | None = None
        self.last_result: maps.LinkResult | None = None
        self.choose_links = self._pick
        self.profile = tk.StringVar(value="compact")
        self.mode = tk.StringVar(value="")
        self.status = tk.StringVar(value="")
        self.link_status = tk.StringVar(value="")
        self.detail_status = tk.StringVar(value="")
        frame = ttk.Frame(parent, style="ProjectCard.TFrame")
        frame.grid(row=5, sticky="ew", pady=(12, 0))
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text="Карта зависимостей Git", style="ProjectCardTitle.TLabel").grid(sticky="w")
        self.selector = ttk.Combobox(frame, values=tuple(_MODES), textvariable=self.profile, state="readonly", width=16)
        self.selector.grid(row=1, sticky="w")
        self.labels: list[Label] = []
        self._label(ttk, frame, self.mode, 2)
        actions = ttk.Frame(frame, style="ProjectCard.TFrame")
        actions.grid(row=3, sticky="ew")
        # Two short rows keep controls accessible in a narrow chat column.
        self.start_button = ttk.Button(actions, text="Построить карту", command=self.start)
        self.resume_button = ttk.Button(actions, text="Продолжить", command=self.resume)
        self.pause_button = ttk.Button(actions, text="Пауза", command=self.pause)
        self.cancel_button = ttk.Button(actions, text="Отменить", command=self.cancel)
        for i, button in enumerate((self.start_button, self.resume_button, self.pause_button, self.cancel_button)):
            button.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 4), pady=2)
        self.inspect_button = ttk.Button(frame, text="Состояние карты", command=self.inspect)
        self.inspect_button.grid(row=4, sticky="w", pady=4)
        self._label(ttk, frame, self.status, 5)
        self.links_button = ttk.Button(frame, text="Связи из карты…", command=self.query)
        self.links_button.grid(row=6, sticky="w", pady=(8, 4))
        self.effective_button = ttk.Button(frame, text="Проверить привязки имён…", command=partial(self.query, effective=True))
        self.effective_button.grid(row=11, sticky="w", pady=2)
        self._label(ttk, frame, self.link_status, 7)
        self.detail_button = ttk.Button(frame, text="Подробнее о связях", command=self.detail)
        self.detail_button.grid(row=8, sticky="w")
        self.next_button = ttk.Button(frame, text="Следующие связи карты", command=self.next_links)
        self.next_button.grid(row=9, sticky="w", pady=2)
        self._label(ttk, frame, self.detail_status, 10)
        self.profile.trace_add("write", self._profile_changed)

    def _label(self, ttk, frame, variable, row: int) -> None:
        label = ttk.Label(frame, textvariable=variable, style="ProjectCard.TLabel", justify="left", wraplength=420)
        label.grid(row=row, sticky="ew")
        self.labels.append(label)

    def wrap(self, width: int) -> None:
        for label in self.labels:
            label.configure(wraplength=max(1, width - 32))

    @property
    def active(self) -> bool:
        return self.job is not None

    def _scope(self) -> maps.MapScope | None:
        host = self.host
        profile = self.profile.get()
        if (host.store is not None and host.project is not None and host.available and host.section == "chat"
                and not host._index and profile in PROFILES):
            return maps.MapScope(host.project, host.store.directory, profile)
        return None

    def _clear_links(self) -> None:
        self.last_result = None
        self.link_status.set("Выберите функцию из сохранённой карты; вручную вводить SHA не нужно.")
        self.detail_status.set("")

    def refresh(self, ready: bool) -> None:
        scope = self._scope()
        if scope != self.scope:
            self.scope = scope
            self.generation += 1
            if self.job is not None:
                self.job.cancel.set()
            self.status.set("Постройте карту, продолжите сохранённую работу или проверьте её состояние. "
                            "У каждого режима и версии своя карта; старые данные не заменяются.")
            self._clear_links()
        profile = self.profile.get()
        if profile in PROFILES:
            self.mode.set(f"Режим: {_MODES[profile]} значащих токенов на файл\nВерсия: {PROFILES[profile].analyzer}")
        ready = ready and scope is not None and not self.active
        self.selector.configure(state="readonly" if ready else "disabled")
        for button in (self.start_button, self.resume_button, self.inspect_button, self.links_button, self.effective_button):
            button.configure(state="normal" if ready else "disabled")
        stopping = self.job is not None and not self.job.cancel.is_set()
        self.pause_button.configure(state="normal" if stopping else "disabled")
        self.cancel_button.configure(state="normal" if stopping else "disabled")
        self.detail_button.configure(state="normal" if ready and self.last_result is not None else "disabled")
        if self.last_result is not None and self.last_result.continuation is not None and self.detail_status.get():
            self.next_button.grid()
            self.next_button.configure(state="normal" if ready else "disabled")
        else:
            self.next_button.grid_remove()

    def _profile_changed(self, *_args) -> None:
        self.refresh(not self.host._busy and self.host.tasks.editor is None)

    def _ready(self) -> bool:
        return (self._scope() is not None and self.scope == self._scope() and not self.active
                and not self.host._busy and self.host.tasks.editor is None)

    def _launch(self, work: _Work, message: str) -> None:
        if not self._ready() or self.scope is None:
            return
        job = _Job(self.scope, self.generation, work)
        self.job = job
        self.host._busy = True
        self.status.set(message)
        self.host._refresh()
        try:
            job.thread.start()
        except RuntimeError:
            self.job = None
            self.host._busy = False
            self.status.set("Не удалось начать локальную операцию.")
            self.host._refresh()
            return
        self.host.parent.after(50, partial(self._poll, job))

    def _map(self, resume: bool) -> None:
        if self._ready() and self.scope is not None:
            self._clear_links()
            self._launch(partial(_build, self.scope, self.policy, self.byte_budget, resume), "Проверяю карту…")

    def start(self) -> None:
        self._map(False)

    def resume(self) -> None:
        self._map(True)

    def inspect(self) -> None:
        if self._ready() and self.scope is not None:
            self._clear_links()
            self._launch(partial(_read, partial(maps.inspect_map, self.scope)), "Проверяю сохранённое состояние…")

    def _pick(self) -> tuple[str, str] | None:
        from tkinter import simpledialog
        path = simpledialog.askstring("Связи из карты", "Относительный путь Python, например pkg/use.py:",
                                      parent=self.host.root)
        if path is None:
            return None
        symbol = simpledialog.askstring("Связи из карты", "Имя функции, например wrapper или Class.method:",
                                        parent=self.host.root)
        return (path, symbol) if symbol is not None else None

    def query(self, *, effective: bool = False) -> None:
        if not self._ready() or self.scope is None:
            return
        scope, generation = self.scope, self.generation
        try:
            selection = self.choose_links()
        except Exception:  # noqa: BLE001
            self.link_status.set("Не удалось открыть выбор функции.")
            return
        if scope != self._scope() or generation != self.generation or not self._ready():
            return
        if selection is None:
            return
        self._clear_links()
        read = partial(maps.observe_links, scope, *selection)
        self._launch(partial(_read, partial(read, effective=True) if effective else read), "Читаю сохранённую карту…")

    def detail(self) -> None:
        if self._ready() and self.last_result is not None:
            self.detail_status.set("" if self.detail_status.get() else _link_text(self.last_result, detail=True))
            self.host._refresh()

    def next_links(self) -> None:
        if not self._ready() or self.scope is None or self.last_result is None or not self.detail_status.get():
            return
        cursor = self.last_result.continuation
        if cursor is not None:
            work = partial(maps.observe_links, self.scope, cursor.path, cursor.symbol, continuation=cursor)
            if cursor.proof_scope is not None:
                work = partial(work, effective=True)
            self._launch(partial(_read, work), "Читаю следующую часть той же карты…")

    def _stop(self, intent: str) -> None:
        if self.job is not None and not self.job.cancel.is_set():
            self.job.intent = intent
            self.job.cancel.set()
            self.status.set("Запрошена остановка. Жду завершения текущей операции…")
            self.host._refresh()

    def pause(self) -> None:
        self._stop("pause")

    def cancel(self) -> None:
        self._stop("cancel")

    def defer_stop(self, action: Callable[[], None], *, close: bool = False) -> None:
        job = self.job
        if job is not None:
            if not job.closing:
                job.deferred, job.closing = action, close
            self._stop("cancel")

    def _show(self, job: _Job, result: _Result | None) -> None:
        if result is None or job.scope != self._scope() or job.generation != self.generation:
            return
        if isinstance(result, MapUpdate):
            progress = _progress_text(result, job.intent)
            if result.stage not in _TERMINAL and job.cancel.is_set():
                progress += "\nЗапрошена остановка. Жду завершения текущей операции…"
            self.status.set(progress)
        elif isinstance(result, maps.MapInspection):
            self.status.set(_inspection_text(result))
        elif isinstance(result, maps.LinkResult):
            if job.cancel.is_set():
                self.status.set("Чтение отменено. Предыдущие сведения сохранены.")
                return
            self.status.set(_graph_summary(result.graph) if result.graph else "Нет подтверждённой сохранённой карты.")
            self.last_result = result
            self.link_status.set(_link_text(result))
            if self.detail_status.get():
                self.detail_status.set(_link_text(result, detail=True))
        else:
            self.status.set("Операция не подтверждена. " + _reason_text(result.reason))

    def _poll(self, job: _Job) -> None:
        if self.job is not job:
            return
        # Apply completion only once the real worker has dropped its lock and exited.
        if job.thread.is_alive():
            self._show(job, job.take(progress_only=True))
            self.host.parent.after(50, partial(self._poll, job))
            return
        job.thread.join()
        self._show(job, job.take())
        self.job = None
        self.host._busy = False
        self.host._refresh()
        if job.deferred is not None:
            job.deferred()
