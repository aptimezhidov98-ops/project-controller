"""Local project conversations in Tk. Every storage operation runs off the UI thread."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from .project_resources import ProjectResourcePanel
from .project_task_panel import ProjectTaskPanel
from .workspace_store import (
    Conversation,
    Draft,
    Page,
    Project,
    WorkspaceError,
    WorkspaceStore,
    validate_draft,
    workspace_directory,
)

if TYPE_CHECKING:
    import tkinter
    from tkinter import ttk

_T = TypeVar("_T")
_BOUNDARY = ("Записи не отправляются модели и не становятся задачами. "
             "Проверки — в разделе «План задач», условные остатки — в «Лимиты (оценка)».")
_LOCAL = "Текст сохраняется на этом компьютере. Не вводите пароли и ключи."


def _configure_styles(ttk, root) -> None:
    style = ttk.Style(root)
    style.configure("ProjectShell.TFrame", background="#262b31")
    style.configure("ProjectShell.TLabel", background="#262b31", foreground="#f2f5f8",
                    font="TkHeadingFont")
    style.configure("ProjectPaper.TFrame", background="#fafbfd")
    style.configure("ProjectPaper.TLabel", background="#fafbfd", foreground="#202934")
    style.configure("ProjectTitle.TLabel", background="#fafbfd", foreground="#18222e",
                    font="TkHeadingFont")
    style.configure("ProjectPrimary.TButton", padding=(14, 8), font="TkHeadingFont")
    style.configure("ProjectAccent.TFrame", background="#2b567e")
    style.configure("ProjectList.Treeview", background="#30363e", fieldbackground="#30363e",
                    foreground="#f2f5f8")
    style.map("ProjectList.Treeview", background=[("selected", "#245589")],
              foreground=[("selected", "#ffffff")])


@dataclass(frozen=True)
class SaveIntent:
    project_id: str
    conversation_id: str
    message_id: str
    body: str
    new_conversation: bool


@dataclass(frozen=True)
class ProjectSelection:
    project: Project
    available: bool
    conversations: Page[Conversation]


@dataclass(frozen=True)
class Saved:
    draft: Draft
    history: Page[Draft] | None
    conversations: Page[Conversation] | None


def _open_store() -> WorkspaceStore:
    return WorkspaceStore(workspace_directory())


def _select(store: WorkspaceStore, project: Project) -> ProjectSelection:
    return ProjectSelection(project, store.project_available(project), store.conversations(project.id))


def _persist(store: WorkspaceStore, intent: SaveIntent) -> Saved:
    draft = store.save_draft(intent.project_id, intent.conversation_id, intent.message_id, intent.body,
                             new_conversation=intent.new_conversation)
    # The commit is confirmed independently of these optional subsequent reads.
    try:
        history = store.messages(intent.project_id, intent.conversation_id)
        conversations = store.conversations(intent.project_id) if intent.new_conversation else None
    except WorkspaceError:
        return Saved(draft, None, None)
    return Saved(draft, history, conversations)


def _scrolled_text(tk, ttk, frame, *, width: int, height: int) -> tkinter.Text:
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    field = tk.Text(frame, wrap="word", font="TkDefaultFont", width=width, height=height, padx=10, pady=8,
                    undo=False, exportselection=False, background="#ffffff", foreground="#202934",
                    insertbackground="#202934", selectbackground="#245589", selectforeground="#ffffff")
    scroll = ttk.Scrollbar(frame, orient="vertical", command=field.yview)
    field.configure(yscrollcommand=scroll.set)
    field.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    return field


def _tree(ttk, frame) -> ttk.Treeview:
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    tree = ttk.Treeview(frame, show="tree", selectmode="browse", height=5, style="ProjectList.Treeview")
    tree.column("#0", width=210, stretch=True)
    scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tree.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    return tree


def _replace(field: tkinter.Text, text: str, *, readonly: bool = True) -> None:
    field.configure(state="normal")
    field.delete("1.0", "end")
    field.insert("1.0", text)
    field.configure(state="disabled" if readonly else "normal")


class ProjectWorkspace:
    """A project picker, stored draft history, and a single explicit save at a time."""

    def __init__(
        self, tk, ttk, parent: ttk.Frame, root: tkinter.Tk, *,
        store_factory: Callable[[], WorkspaceStore] = _open_store,
        choose_folder: Callable[[], str] | None = None,
        decide: Callable[[], bool | None] | None = None,
        choose_task_file: Callable[[str, str], str] | None = None,
    ) -> None:
        self.parent, self.root = parent, root
        self.store_factory = store_factory
        self.choose_folder = choose_folder or self._pick_folder
        self.decide = decide or self._decide
        self.choose_task_file = choose_task_file
        self.store: WorkspaceStore | None = None
        self.project: Project | None = None
        self.available = False
        self.conversation_id: str | None = None
        self.new = False
        self.pending: SaveIntent | None = None
        self.projects: dict[str, Project] = {}
        self.conversations: dict[str, Conversation] = {}
        self.project_before: int | None = None
        self.conversation_before: int | None = None
        self.history_page: Page[Draft] = Page((), None)
        self._busy = False
        self._results: SimpleQueue[Callable[[], None]] = SimpleQueue()
        self.status = tk.StringVar(value="Открываю локальное хранилище…")
        self.heading = tk.StringVar(value="Выберите папку проекта")
        self.location = tk.StringVar(value="")
        self._wide, self._inspector_visible = True, False
        self._last_control: tkinter.Misc | None = None
        self.root.bind("<FocusIn>", self._remember_focus, add="+")
        _configure_styles(ttk, root)
        self._build(tk, ttk)
        self._render()
        self.open_store()

    def _build(self, tk, ttk) -> None:
        parent = self.parent
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)
        header = ttk.Frame(parent, style="ProjectShell.TFrame", padding=(12, 6))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Мои проекты", style="ProjectShell.TLabel").grid(row=0, column=0, sticky="w")
        self.details_toggle = ttk.Button(header, text="Скрыть сведения", command=self.toggle_inspector)
        self.details_toggle.grid(row=0, column=1, sticky="e")
        self.banner = ttk.Label(parent, textvariable=self.location, style="ProjectTitle.TLabel", justify="left", wraplength=480)
        self.banner.grid(row=1, column=0, sticky="ew", pady=(6, 12))
        body = ttk.Frame(parent)
        body.grid(row=2, column=0, sticky="nsew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        self._build_sidebar(ttk, body)
        self._build_center(tk, ttk, body)
        self.inspector_frame = ttk.Frame(body, padding=(12, 0, 0, 0))
        self.inspector_frame.grid(row=0, column=2, sticky="nsew")
        self.inspector_frame.columnconfigure(0, weight=1)
        self.inspector_frame.rowconfigure(1, weight=1)
        ttk.Label(self.inspector_frame, text="Сведения", style="Status.TLabel").grid(row=0, column=0, sticky="w")
        details = ttk.Frame(self.inspector_frame)
        details.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.inspector = _scrolled_text(tk, ttk, details, width=28, height=8)
        body.bind("<Configure>", self._resize)

    def _build_sidebar(self, ttk, body) -> None:
        self.sidebar = ttk.Frame(body, style="ProjectShell.TFrame", padding=8)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.columnconfigure(0, weight=1)
        self.sidebar.rowconfigure(2, weight=1)
        self.sidebar.rowconfigure(4, weight=1)
        self.add = ttk.Button(self.sidebar, text="Выбрать другую папку…", command=self.add_folder)
        self.add.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(self.sidebar, text="Проекты", style="ProjectShell.TLabel").grid(row=1, column=0, sticky="w")
        project_frame = ttk.Frame(self.sidebar)
        project_frame.grid(row=2, column=0, sticky="nsew")
        self.project_tree = _tree(ttk, project_frame)
        self.project_tree.bind("<<TreeviewSelect>>", self.project_selected)
        self.more_projects = ttk.Button(self.sidebar, text="Ещё проекты", command=self.load_more_projects)
        self.more_projects.grid(row=3, column=0, sticky="ew", pady=(2, 10))
        self.groups = ttk.Frame(self.sidebar, style="ProjectShell.TFrame")
        self.groups.grid(row=4, column=0, sticky="nsew")
        self.groups.columnconfigure(0, weight=1)
        self.groups.rowconfigure(2, weight=1)
        ttk.Label(self.groups, text="Группы записей", style="ProjectShell.TLabel").grid(row=0, column=0, sticky="w")
        self.new_button = ttk.Button(self.groups, text="Новая группа записей", command=self.new_conversation)
        self.new_button.grid(row=1, column=0, sticky="ew", pady=(2, 6))
        conversations = ttk.Frame(self.groups)
        conversations.grid(row=2, column=0, sticky="nsew")
        self.conversation_tree = _tree(ttk, conversations)
        self.conversation_tree.bind("<<TreeviewSelect>>", self.conversation_selected)
        self.more_conversations = ttk.Button(self.groups, text="Ещё группы", command=self.load_more_conversations)
        self.more_conversations.grid(row=3, column=0, sticky="ew", pady=(2, 0))
        self.retry_open = ttk.Button(self.sidebar, text="Повторить открытие", command=self.open_store)
        self.retry_open.grid(row=8, column=0, sticky="ew", pady=(8, 0))

    def _build_center(self, tk, ttk, body) -> None:
        self.center = ttk.Frame(body, style="ProjectPaper.TFrame")
        self.center.grid(row=0, column=1, sticky="nsew")
        self.center.columnconfigure(0, weight=1)
        self.center.rowconfigure(0, weight=1)
        self._build_welcome(ttk)
        self.sections = ttk.Notebook(self.center)
        self.sections.grid(row=0, column=0, sticky="nsew")
        conversation = ttk.Frame(self.sections, padding=8, style="ProjectPaper.TFrame")
        task_frame = ttk.Frame(self.sections, padding=4)
        resource_frame = ttk.Frame(self.sections, padding=4)
        self.sections.add(conversation, text="Мои записи")
        self.sections.add(task_frame, text="План задач")
        self.sections.add(resource_frame, text="Лимиты (оценка)")
        self.sections.select(conversation)
        self.tasks = ProjectTaskPanel(tk, ttk, task_frame, self.root, start=self._start,
                                     changed=self._refresh, choose_file=self.choose_task_file)
        self.resources = ProjectResourcePanel(tk, ttk, resource_frame, self.root, start=self._start, changed=self._refresh)
        conversation.columnconfigure(0, weight=1)
        conversation.rowconfigure(2, weight=1)
        conversation.rowconfigure(4, weight=0)
        title = ttk.Label(conversation, textvariable=self.heading, style="ProjectTitle.TLabel", justify="left")
        title.grid(row=0, column=0, sticky="ew")
        pages = ttk.Frame(conversation, style="ProjectPaper.TFrame")
        pages.grid(row=1, column=0, sticky="ew", pady=(4, 4))
        self.older = ttk.Button(pages, text="Ранее", command=self.older_messages)
        self.older.grid(row=0, column=0, sticky="w")
        self.latest = ttk.Button(pages, text="Последние", command=self.latest_messages)
        self.latest.grid(row=0, column=1, padx=6, sticky="w")
        history_frame = ttk.Frame(conversation)
        history_frame.grid(row=2, column=0, sticky="nsew")
        self.history = _scrolled_text(tk, ttk, history_frame, width=1, height=8)
        self.history.tag_configure("sender", font="TkHeadingFont", spacing1=10, spacing3=4)
        self.history.tag_configure("body", spacing3=12)
        ttk.Label(conversation, text="Текст записи · не вводите пароли и ключи", style="ProjectPaper.TLabel").grid(
            row=3, column=0, sticky="w", pady=(12, 4))
        input_frame = ttk.Frame(conversation)
        input_frame.grid(row=4, column=0, sticky="nsew")
        self.composer = _scrolled_text(tk, ttk, input_frame, width=1, height=5)
        self.composer.bind("<Tab>", lambda event: self._focus(event, forward=True))
        self.composer.bind("<Shift-Tab>", lambda event: self._focus(event, forward=False))
        actions = ttk.Frame(conversation, style="ProjectPaper.TFrame")
        actions.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        self.save_button = ttk.Button(actions, text="Сохранить локально", style="ProjectPrimary.TButton", command=self.save)
        self.save_button.grid(row=0, column=0, sticky="w")
        self.copy_button = ttk.Button(actions, text="Копировать текст", command=self.copy)
        self.copy_button.grid(row=0, column=1, sticky="w", padx=8)
        self.status_label = ttk.Label(conversation, textvariable=self.status, justify="left", style="ProjectPaper.TLabel")
        self.status_label.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        conversation.bind("<Configure>", lambda event: self._wrap_center(title, event.width))

    def _build_welcome(self, ttk) -> None:
        self.welcome = ttk.Frame(self.center, padding=16, style="ProjectPaper.TFrame")
        self.welcome.grid(row=0, column=0, sticky="nsew")
        self.welcome.columnconfigure(0, weight=1)
        ttk.Label(self.welcome, text="С какого проекта начнём?", style="ProjectTitle.TLabel").grid(sticky="w")
        help_text = ttk.Label(self.welcome, justify="left", style="ProjectPaper.TLabel",
                              text="Выберите существующую папку. Если папки ещё нет, создайте её в Проводнике.")
        help_text.grid(row=1, column=0, sticky="ew", pady=(6, 12))
        accent = ttk.Frame(self.welcome, style="ProjectAccent.TFrame", padding=(4, 0, 0, 0))
        accent.grid(row=2, column=0, sticky="w")
        self.start_button = ttk.Button(accent, text="Выбрать папку проекта…", style="ProjectPrimary.TButton",
                                       command=self.add_folder)
        self.start_button.grid(sticky="w")
        message = ttk.Label(self.welcome, textvariable=self.status, style="ProjectPaper.TLabel")
        message.grid(row=3, column=0, sticky="ew", pady=8)
        def wrap(event):
            for label in (help_text, message):
                label.configure(wraplength=max(1, event.width - 32))
        self.welcome.bind("<Configure>", wrap)

    def _remember_focus(self, event) -> None:
        control = event.widget
        ancestor = control
        while ancestor is not None:
            if ancestor is self.parent:
                self._last_control = control
                return
            ancestor = getattr(ancestor, "master", None)

    def focus_workspace(self) -> None:
        previous = self._last_control
        if previous is not None and previous.winfo_exists() and previous.winfo_ismapped():
            previous.focus_set()
        else:
            (self.project_tree if self.project is not None else self.start_button).focus_set()

    def request_navigation(self, action: Callable[[], None]) -> None:
        """Leave personal data only after the existing editor/save guard allows it."""
        self._guard(action)

    def _wrap_center(self, title, width: int) -> None:
        title.configure(wraplength=max(1, width))
        self.status_label.configure(wraplength=max(1, width))
        if width < self.save_button.winfo_reqwidth() + self.copy_button.winfo_reqwidth() + 16:
            self.copy_button.grid(row=1, column=0, sticky="w", padx=0, pady=(4, 0))
        else:
            self.copy_button.grid(row=0, column=1, sticky="w", padx=8, pady=0)

    @staticmethod
    def _focus(event, *, forward: bool) -> str:
        widget = event.widget.tk_focusNext() if forward else event.widget.tk_focusPrev()
        widget.focus_set()
        return "break"

    def _resize(self, event) -> None:
        self.banner.configure(wraplength=max(1, event.width))
        wide = event.width >= (self.sidebar.winfo_reqwidth() + self.inspector_frame.winfo_reqwidth()
                               + self.save_button.winfo_reqwidth() + self.copy_button.winfo_reqwidth() + 16)
        if wide != self._wide:
            self._wide = wide
            self._layout_inspector()

    def toggle_inspector(self) -> None:
        self._inspector_visible = not self._inspector_visible
        self._layout_inspector()

    def _layout_inspector(self) -> None:
        self.details_toggle.configure(text="Скрыть сведения" if self._inspector_visible else "Показать сведения")
        if not self._inspector_visible or self.project is None:
            self.inspector_frame.grid_remove()
            self.center.grid()
        elif self._wide:
            self.center.grid()
            self.inspector_frame.grid(column=2)
        else:
            self.center.grid_remove()
            self.inspector_frame.grid(column=1)

    def _start(self, work: Callable[[], _T], complete: Callable[[_T], None], *,
               failure: Callable[[str], None] | None = None) -> None:
        if self._busy:
            return
        fail = failure or self._failure

        def run() -> None:
            try:
                value = work()
            except WorkspaceError as error:
                callback = partial(fail, str(error))
            except Exception:  # noqa: BLE001 - never disclose storage errors or draft contents.
                callback = partial(fail, "Не удалось подтвердить локальную операцию.")
            else:
                callback = partial(complete, value)
            self._results.put(callback)

        self._busy = True
        self._refresh()
        try:
            Thread(target=run, daemon=False).start()
        except RuntimeError:
            self._results.put(partial(fail, "Не удалось начать локальную операцию."))
        self.parent.after(50, self._poll)

    def _poll(self) -> None:
        try:
            callback = self._results.get_nowait()
        except Empty:
            self.parent.after(50, self._poll)
            return
        self._busy = False
        callback()

    def _failure(self, message: str) -> None:
        suffix = " Повторите сохранение того же текста или явно отмените черновик." if self.pending else ""
        self.status.set(message + suffix)
        self._refresh()

    def open_store(self) -> None:
        if self.store is not None or self._busy:
            return

        def load() -> tuple[WorkspaceStore, Page[Project]]:
            store = self.store_factory()
            return store, store.projects()

        self._start(load, self._opened)

    def _opened(self, result: tuple[WorkspaceStore, Page[Project]]) -> None:
        self.store, page = result
        self._show_projects(page, append=False)
        self.status.set("Или выберите сохранённый проект слева." if page.items else "")
        self._render()

    def _pick_folder(self) -> str:
        from tkinter import filedialog

        result = filedialog.askdirectory(parent=self.root, mustexist=True, title="Выберите папку проекта")
        return result if isinstance(result, str) else ""

    def _decide(self) -> bool | None:
        from tkinter import messagebox

        return messagebox.askyesnocancel(
            "Несохранённая запись",
            "Сохранить запись перед переходом?\nДа — сохранить. Нет — отбросить текст в редакторе "
            "(сохранённые записи не удаляются). Отмена — остаться.",
            parent=self.root,
        )

    def _body(self) -> str:
        return self.composer.get("1.0", "end-1c")

    def _clear(self) -> None:
        self.pending = None
        _replace(self.composer, "", readonly=False)

    def _guard(self, action: Callable[[], None]) -> None:
        if self._busy or self.tasks.editor is not None:
            return
        if not self._body() and self.pending is None:
            action()
            return
        choice = self.decide()
        if choice is True:
            self.save(after=action)
        elif choice is False:
            self._clear()
            action()

    def request_close(self, close: Callable[[], None]) -> bool:
        if self._busy:
            self.status.set("Дождитесь окончания локальной операции перед закрытием.")
            return False
        if self.tasks.editor is not None:
            self.tasks.editor.request_close(close)
            return False
        if not self._body() and self.pending is None:
            return True
        self._guard(close)
        return False

    def add_folder(self) -> None:
        if self.store is None or self._busy or self.tasks.editor is not None:
            return
        try:
            value = self.choose_folder()
        except Exception:  # noqa: BLE001 - picker failure must not discard the editor.
            self.status.set("Не удалось открыть выбор папки.")
            return
        if value:
            self._guard(partial(self._add_folder, value))

    def _add_folder(self, value: str) -> None:
        store = self.store
        if store is None:
            return

        def add() -> tuple[Page[Project], ProjectSelection]:
            project = store.add_project(value)
            return store.projects(), _select(store, project)

        self._start(add, self._added)

    def _added(self, result: tuple[Page[Project], ProjectSelection]) -> None:
        page, selection = result
        self._show_projects(page, append=False)
        if selection.project.id not in self.projects:
            self._insert_project(selection.project)
        self._project_loaded(selection)

    def _insert_project(self, project: Project) -> None:
        if project.id in self.projects:
            return
        self.projects[project.id] = project
        path = Path(project.path)
        # The stored catalog sequence distinguishes even two bindings to the same path.
        # Put it first so a long name cannot hide the distinction in the narrow sidebar.
        title = path.name or project.path
        context = f" · {path.parent.name}" if path.parent.name else ""
        self.project_tree.insert("", "end", iid=project.id, text=f"№{project.seq} {title}{context}")

    def _show_projects(self, page: Page[Project], *, append: bool = True) -> None:
        if not append:
            self.project_tree.delete(*self.project_tree.get_children())
            self.projects.clear()
        for project in page.items:
            self._insert_project(project)
        self.project_before = page.next_before

    def load_more_projects(self) -> None:
        if self.store is not None and self.project_before is not None:
            self._start(partial(self.store.projects, before=self.project_before), self._more_projects_loaded)

    def _more_projects_loaded(self, page: Page[Project]) -> None:
        self._show_projects(page)
        self._refresh()

    def project_selected(self, _event=None) -> None:
        selected = self.project_tree.selection()
        current = self.project.id if self.project else None
        if not selected or selected[0] == current:
            return
        self.project_tree.selection_set(current or ())
        project = self.projects.get(selected[0])
        if project is not None:
            self._guard(partial(self._load_project, project))

    def _load_project(self, project: Project) -> None:
        if self.store is not None:
            self._start(partial(_select, self.store, project), self._project_loaded)

    def _project_loaded(self, selection: ProjectSelection) -> None:
        self.project, self.available = selection.project, selection.available
        self.tasks.bind_project(selection.project)
        self.resources.bind_project(selection.project)
        self.project_tree.selection_set(self.project.id)
        self._clear()
        self.conversation_id, self.new = None, False
        self.history_page = Page((), None)
        self._show_conversations(selection.conversations, append=False)
        self.status.set("Выберите группу записей слева или создайте новую." if self.available else
                        "Папка недоступна или заменена. Старая история доступна только для чтения.")
        self._render()

    def _show_conversations(self, page: Page[Conversation], *, append: bool = True) -> None:
        if not append:
            self.conversation_tree.delete(*self.conversation_tree.get_children())
            self.conversations.clear()
        for conversation in page.items:
            if conversation.id not in self.conversations:
                self.conversations[conversation.id] = conversation
                self.conversation_tree.insert("", "end", iid=conversation.id, text=conversation.title)
        self.conversation_before = page.next_before
        self.conversation_tree.selection_set(self.conversation_id if self.conversation_id in self.conversations else ())

    def load_more_conversations(self) -> None:
        if self.store is not None and self.project is not None and self.conversation_before is not None:
            self._start(partial(self.store.conversations, self.project.id, before=self.conversation_before),
                        self._more_conversations_loaded)

    def _more_conversations_loaded(self, page: Page[Conversation]) -> None:
        self._show_conversations(page)
        self._refresh()

    def new_conversation(self) -> None:
        if self.project is not None and self.available:
            self._guard(self._new_conversation)

    def _new_conversation(self) -> None:
        self.conversation_id, self.new = str(uuid4()), True
        self.history_page = Page((), None)
        self.conversation_tree.selection_set(())
        self.status.set("Группа появится в списке после первого сохранения.")
        self._render()
        self.composer.focus_set()

    def conversation_selected(self, _event=None) -> None:
        selected = self.conversation_tree.selection()
        if not selected or selected[0] == self.conversation_id:
            return
        current = self.conversation_id if self.conversation_id in self.conversations else ()
        self.conversation_tree.selection_set(current)
        conversation = self.conversations.get(selected[0])
        if conversation is not None:
            self._guard(partial(self._load_conversation, conversation))

    def _load_conversation(self, conversation: Conversation) -> None:
        if self.store is not None and self.project is not None:
            self._start(partial(self.store.messages, self.project.id, conversation.id),
                        partial(self._conversation_loaded, conversation.id))

    def _conversation_loaded(self, conversation_id: str, page: Page[Draft]) -> None:
        self._clear()
        self.conversation_id, self.new = conversation_id, False
        self.history_page = page
        self.conversation_tree.selection_set(conversation_id)
        self.status.set("Сохранённая история. " + _BOUNDARY)
        self._render()

    def _read_history(self, before: int | None) -> None:
        if self.store is not None and self.project is not None and self.conversation_id is not None and not self.new:
            self._start(partial(self.store.messages, self.project.id, self.conversation_id, before=before),
                        self._history_loaded)

    def older_messages(self) -> None:
        if self.history_page.next_before is not None:
            self._read_history(self.history_page.next_before)

    def latest_messages(self) -> None:
        self._read_history(None)

    def _history_loaded(self, page: Page[Draft]) -> None:
        self.history_page = page
        self._render()

    def save(self, *, after: Callable[[], None] | None = None) -> None:
        if self._busy or self.tasks.editor is not None or self.store is None or self.project is None or self.conversation_id is None:
            return
        body = self._body()
        try:
            validate_draft(body)
        except WorkspaceError as error:
            self.status.set(str(error))
            return
        if self.pending is not None and self.pending.body != body:
            self.status.set("Повторите исходное поручение или явно отмените его.")
            return
        if self.pending is None:
            if not self.available:
                self.status.set("Папка проекта недоступна.")
                return
            self.pending = SaveIntent(self.project.id, self.conversation_id, str(uuid4()), body, self.new)
        self.status.set("Сохраняю локально…")
        self._start(partial(_persist, self.store, self.pending), partial(self._saved, after))

    def _saved(self, after: Callable[[], None] | None, result: Saved) -> None:
        self._clear()
        self.new = False
        self.history_page = result.history or Page((result.draft,), None)
        if result.conversations is not None:
            self._show_conversations(result.conversations, append=False)
        self.status.set(f"Сохранено локально · {self._time(result.draft.saved_at)}"
                        + (" · Историю нужно обновить." if result.history is None else ""))
        self._render()
        if after is not None:
            after()

    def copy(self) -> None:
        body = self._body() or (self.history_page.items[0].body if self.history_page.items else "")
        if body:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(body)
            except Exception:  # noqa: BLE001 - clipboard contention leaves the text intact.
                self.status.set("Не удалось скопировать. Текст остался в приложении.")
                return
            self.status.set("Текст скопирован. Ничего не отправлено.")
        else:
            self.status.set("Введите текст или откройте сохранённую группу записей.")

    @staticmethod
    def _time(value: str) -> str:
        return value.replace("T", " ")[:19] + " UTC"

    def _render(self) -> None:
        label = "Выберите папку проекта"
        if self.project is not None:
            title = self.conversations.get(self.conversation_id or "")
            label = (Path(self.project.path).name or self.project.path) + " · " + (
                "Новая группа записей" if self.new else title.title if title else "Мои записи")
        self._layout_selection()
        self.heading.set(label)
        self.history.configure(state="normal")
        self.history.delete("1.0", "end")
        if not self.history_page.items:
            self.history.insert("end", "Здесь будут сохранённые записи. Ничего не отправляется модели.")
        for draft in reversed(self.history_page.items):
            self.history.insert("end", f"Вы · {self._time(draft.saved_at)}\n", "sender")
            self.history.insert("end", draft.body + "\n\n", "body")
        self.history.configure(state="disabled")
        self.history.see("end")
        details = _BOUNDARY + "\n\n" + _LOCAL
        if self.store is not None:
            details += f"\n\nХранилище\n{self.store.directory}"
        if self.project is not None:
            details += f"\n\nПапка проекта\n{self.project.path}\n"
            details += "При выборе идентификатор папки совпадал" if self.available else "При выборе папка недоступна или заменена"
        if self.history_page.items:
            details += "\n\nВремя последнего показанного сохранения\n" + self._time(self.history_page.items[0].saved_at)
        _replace(self.inspector, details)
        self._refresh()

    def _layout_selection(self) -> None:
        selected = self.project is not None
        if self.project is not None:
            access = "При выборе папка доступна" if self.available else "Папка недоступна или заменена · только для чтения"
            name = Path(self.project.path).name or self.project.path
            self.location.set(f"№{self.project.seq} {name} · {access}\n{self.project.path}")
        for widget in (self.sections, self.groups, self.banner, self.details_toggle, self.add):
            if selected:
                widget.grid()
            else:
                widget.grid_remove()
        if selected:
            self.welcome.grid_remove()
        else:
            self.welcome.grid()
        # The sidebar is unnecessary before there is a project to reopen; retain
        # the retry action there if the local store could not be opened.
        if self.projects or (self.store is None and not self._busy):
            self.sidebar.grid()
        else:
            self.sidebar.grid_remove()
        self._layout_inspector()

    def _refresh(self) -> None:
        worker_ready = self.store is not None and not self._busy
        ready = worker_ready and self.tasks.editor is None
        editing = ready and self.project is not None and self.conversation_id is not None and self.available
        states = (
            (self.start_button, ready), (self.add, ready), (self.retry_open, not self._busy and self.store is None),
            (self.new_button, ready and self.project is not None and self.available),
            (self.more_projects, ready and self.project_before is not None),
            (self.more_conversations, ready and self.conversation_before is not None),
            (self.older, ready and self.history_page.next_before is not None),
            (self.latest, ready and self.conversation_id is not None and not self.new),
            (self.save_button, editing or (ready and self.pending is not None)),
            (self.copy_button, ready and self.conversation_id is not None),
        )
        for button, enabled in states:
            button.configure(state="normal" if enabled else "disabled")
        if self.store is None and not self._busy:
            self.sidebar.grid()
            self.retry_open.grid()
        else:
            self.retry_open.grid_remove()
        # A failed/uncertain commit pins the same message ID and exact text until
        # retry succeeds or the owner explicitly discards the editor contents.
        self.composer.configure(state="normal" if editing and self.pending is None else "disabled")
        self.tasks.refresh(worker_ready)
        self.resources.refresh(ready and self.available)
