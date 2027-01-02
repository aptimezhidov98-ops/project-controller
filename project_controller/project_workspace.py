"""Local project conversations in Tk. Every storage operation runs off the UI thread."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from .automation_editor_window import AutomationEditorWindow
from .dependency_links import OPERATION, DependencyLinksRequest, run_operation
from .project_history_window import ProjectHistoryWindow
from .project_map_panel import ProjectMapPanel
from .project_plan_view import PlanObservation
from .project_resources import ProjectResourcePanel
from .project_task_panel import ProjectTaskPanel
from .workspace_presentation import hint_button, scroll_surface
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
             "Проверки — в разделе «Проверка и приёмка», условные остатки — в «Лимиты (оценка)».")
_LOCAL = "Текст сохраняется на этом компьютере. Не вводите пароли и ключи."
_CHAT_BOUNDARY = ("ИИ не подключён: ответов и отправки нет. Чат и заметки используют одну локальную историю; "
                  "поручения не становятся задачами автоматически.")
_CHAT_EMPTY = "Локальный план в этой беседе ещё не сверен."
_LINKS_EMPTY = "Связи функции в этой беседе ещё не запрошены."

_SECTIONS = {
    "work": "Рабочая область",
    "chat": "Чат · локальные черновики",
    "notes": "Заметки и поручения",
    "plan": "План задач",
    "review": "Проверка и приёмка",
    "resources": "Лимиты (оценка)",
}


def _color_button_layout(style) -> None:
    # Native Windows themes can ignore ttk background colors. Borrow only the
    # standard Tk clam border for our two named styles, not the global theme.
    if "clam" not in style.theme_names():
        return
    if "ProjectButton.border" not in style.element_names():
        style.element_create("ProjectButton.border", "from", "clam", "Button.border")
    layout = [("ProjectButton.border", {"sticky": "nswe", "children": [
        ("Button.focus", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ]})]
    for name in ("ProjectPrimary.TButton", "ProjectNav.TButton"):
        style.layout(name, layout)


def configure_workspace_styles(ttk, root) -> None:
    style = ttk.Style(root)
    _color_button_layout(style)
    style.configure("ProjectHeader.TFrame", background="#232930")
    style.configure("ProjectHeader.TLabel", background="#232930", foreground="#f3f5f7",
                    font=("Segoe UI", 13, "bold"))
    style.configure("ProjectBanner.TLabel", background="#353d46", foreground="#dce3eb",
                    padding=("12p", "7p"))
    style.configure("ProjectShell.TFrame", background="#2b333d")
    style.configure("ProjectShell.TLabel", background="#2b333d", foreground="#f3f5f7", font="TkHeadingFont")
    style.configure("ProjectMuted.TLabel", background="#2b333d", foreground="#cbd4dd")
    style.configure("ProjectPaper.TFrame", background="#f7f8fa")
    style.configure("ProjectPaper.TLabel", background="#f7f8fa", foreground="#202936")
    style.configure("ProjectTitle.TLabel", background="#f7f8fa", foreground="#202936", font=("Segoe UI", 17, "bold"))
    style.configure("ProjectCard.TFrame", background="#ffffff", borderwidth=1, relief="solid")
    style.configure("ProjectCard.TLabel", background="#ffffff", foreground="#202936")
    style.configure("ProjectCardTitle.TLabel", background="#ffffff", foreground="#202936", font=("Segoe UI", 13, "bold"))
    style.configure("ProjectHero.TLabel", background="#ffffff", foreground="#202936", font=("Segoe UI", 22, "bold"))
    style.configure("ProjectPrimary.TButton", padding=("11p", "8p"), font="TkHeadingFont",
                    background="#2b567e", foreground="#ffffff", bordercolor="#2b567e")
    style.map("ProjectPrimary.TButton", background=[("disabled", "#edf0f3"), ("active", "#1c4062")],
              foreground=[("disabled", "#526174")])
    style.configure("ProjectNav.TButton", padding=("8p", "6p"), background="#303944", foreground="#f3f5f7",
                    bordercolor="#8a98a6")
    style.configure("ProjectHidden.TNotebook", borderwidth=0, tabmargins=0)
    style.map("ProjectNav.TButton", background=[("disabled", "#39424c"), ("pressed", "#455463"), ("active", "#3c4651")],
              foreground=[("disabled", "#b8c2cd")])
    style.configure("ProjectAccent.TFrame", background="#2b567e")
    style.configure("ProjectList.Treeview", background="#2b333d", fieldbackground="#2b333d",
                    foreground="#f3f5f7", rowheight="27p")
    style.map("ProjectList.Treeview", background=[("selected", "#455463")],
              foreground=[("selected", "#f3f5f7")])
    style.layout("ProjectHidden.TNotebook.Tab", [])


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
        choose_dependency_links: Callable[[Project], DependencyLinksRequest | None] | None = None,
    ) -> None:
        self.parent, self.root = parent, root
        self.store_factory = store_factory
        self.choose_folder = choose_folder or self._pick_folder
        self.decide = decide or self._decide
        self.choose_task_file = choose_task_file
        self.choose_dependency_links = choose_dependency_links or self._pick_dependency_links
        self.store: WorkspaceStore | None = None
        self.automation_editor: AutomationEditorWindow | None = None
        self.history_window: ProjectHistoryWindow | None = None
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
        self._chat_scope: tuple[Project, str] | None = None
        self._chat_snapshot: tuple[PlanObservation, str | None] | None = None
        self._chat_sequence = 0
        self._links_scope: tuple[Project, str] | None = None
        self._links_sequence = 0
        self._links_request: DependencyLinksRequest | None = None
        self._links_next: str | None = None
        self._links_text = ""
        self._links_cancel: Event | None = None
        self._busy = False
        self._results: SimpleQueue[Callable[[], None]] = SimpleQueue()
        self.status = tk.StringVar(value="Открываю локальное хранилище…")
        self.heading = tk.StringVar(value="Выберите папку проекта")
        self.location = tk.StringVar(value="")
        self.section = "work"
        self._index = True
        self._branch_project: str | None = None
        self._wide, self._inspector_visible = True, False
        self._last_control: tkinter.Misc | None = None
        self.root.bind("<FocusIn>", self._remember_focus, add="+")
        configure_workspace_styles(ttk, root)
        self._build(tk, ttk)
        self._render()
        self.open_store()

    def _build(self, tk, ttk) -> None:
        parent = self.parent
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        body = ttk.Frame(parent, style="ProjectPaper.TFrame")
        body.grid(row=0, column=0, sticky="nsew")
        body.rowconfigure(1, weight=1)
        body.columnconfigure(1, weight=1)
        self.context_header = ttk.Frame(body, style="ProjectPaper.TFrame", padding=("13p", "8p"))
        self.context_header.grid(row=0, column=1, sticky="ew")
        self.context_header.columnconfigure(0, weight=1)
        self.banner = ttk.Label(self.context_header, textvariable=self.location, style="ProjectTitle.TLabel",
                                justify="left", wraplength=420)
        self.banner.grid(row=0, column=0, sticky="ew")
        self.details_toggle = ttk.Button(self.context_header, text="Скрыть сведения", command=self.toggle_inspector)
        self.details_toggle.grid(row=0, column=1, sticky="e")
        self.notice = ttk.Label(self.context_header, textvariable=self.status, style="ProjectPaper.TLabel",
                                justify="left", wraplength=480)
        self.notice.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self._build_sidebar(ttk, body)
        self._build_center(tk, ttk, body)
        self.inspector_frame = ttk.Frame(body, padding=(12, 0, 0, 0))
        self.inspector_frame.grid(row=1, column=2, sticky="nsew")
        self.inspector_frame.columnconfigure(0, weight=1)
        self.inspector_frame.rowconfigure(1, weight=1)
        ttk.Label(self.inspector_frame, text="Сведения", style="Status.TLabel").grid(row=0, column=0, sticky="w")
        details = ttk.Frame(self.inspector_frame)
        details.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.inspector = _scrolled_text(tk, ttk, details, width=28, height=8)
        body.bind("<Configure>", self._resize)

    def _build_sidebar(self, ttk, body) -> None:
        self.sidebar = ttk.Frame(body, style="ProjectShell.TFrame", padding="10p")
        self.sidebar.grid(row=0, column=0, rowspan=2, sticky="nsew")
        self.sidebar.columnconfigure(0, weight=1)
        self.sidebar.rowconfigure(2, weight=1)
        ttk.Label(self.sidebar, text="Мои проекты", style="ProjectShell.TLabel").grid(row=0, column=0, sticky="w")
        self.add = ttk.Button(self.sidebar, text="＋ Добавить проект из папки", style="ProjectNav.TButton",
                              command=self.add_folder)
        self.add.grid(row=1, column=0, sticky="ew", pady=(6, 8))
        project_frame = ttk.Frame(self.sidebar, width="180p", height="180p")
        project_frame.grid_propagate(False)
        project_frame.grid(row=2, column=0, sticky="nsew")
        self.project_tree = _tree(ttk, project_frame)
        self._project_column_width = max(240, round(self.root.winfo_fpixels("180p")))
        self.project_tree.column("#0", width=self._project_column_width, stretch=False)
        navigation_scroll = ttk.Scrollbar(project_frame, orient="horizontal", command=self.project_tree.xview)
        navigation_scroll.grid(row=1, column=0, sticky="ew")
        self.project_tree.configure(xscrollcommand=navigation_scroll.set)
        self.project_tree.bind("<<TreeviewSelect>>", self.project_selected)
        self.more_projects = ttk.Button(self.sidebar, text="Ещё проекты", command=self.load_more_projects)
        self.more_projects.grid(row=3, column=0, sticky="ew", pady=(2, 8))
        self.groups = ttk.Frame(self.sidebar, style="ProjectShell.TFrame")
        self.groups.grid(row=4, column=0, sticky="ew")
        self.groups.columnconfigure(0, weight=1)
        self.new_button = ttk.Button(self.groups, text="＋ Новая группа записей", command=self.new_conversation)
        self.new_button.grid(row=0, column=0, sticky="ew", pady=(2, 6))
        self.more_conversations = ttk.Button(self.groups, text="Ещё группы", command=self.load_more_conversations)
        self.more_conversations.grid(row=1, column=0, sticky="ew")
        self.retry_open = ttk.Button(self.sidebar, text="Повторить открытие", command=self.open_store)
        self.retry_open.grid(row=8, column=0, sticky="ew", pady=(8, 0))

    def _build_center(self, tk, ttk, body) -> None:
        self.center = ttk.Frame(body, style="ProjectPaper.TFrame")
        self.center.grid(row=1, column=1, sticky="nsew")
        self.center.columnconfigure(0, weight=1)
        self.center.rowconfigure(0, weight=1)
        self._build_welcome(tk, ttk)
        self.sections, surface, self.section_scroll = scroll_surface(tk, ttk, self.center)
        self.sections.grid(row=0, column=0, sticky="nsew")
        surface.columnconfigure(0, weight=1)
        surface.rowconfigure(0, weight=1)
        self.pages = {
            key: ttk.Frame(surface, style="ProjectPaper.TFrame", padding=("13p", "16p")) for key in
            ("work", "notes", "plan", "resources")
        }
        self.pages["chat"] = self.pages["notes"]
        self.pages["review"] = self.pages["plan"]
        self._build_dashboard(tk, ttk, self.pages["work"])
        self.section_scroll.bind("<Configure>", self._layout_route_cards, add="+")
        conversation = self.pages["notes"]
        self.tasks = ProjectTaskPanel(tk, ttk, self.pages["plan"], self.root, start=self._start,
                                     changed=self._refresh, choose_file=self.choose_task_file,
                                     open_plan_section=partial(self.open_section, "plan"))
        self.resources = ProjectResourcePanel(tk, ttk, self.pages["resources"], self.root, start=self._start,
                                              changed=self._refresh)
        self._build_notes(tk, ttk, conversation)

    def _build_notes(self, tk, ttk, frame) -> None:
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        self.records_title = tk.StringVar(value=_SECTIONS["notes"])
        title = ttk.Label(frame, textvariable=self.records_title, style="ProjectTitle.TLabel")
        title.grid(row=0, column=0, sticky="w")
        hint_button(tk, ttk, frame, self.root, "Локальные записи", _CHAT_BOUNDARY).grid(
            row=0, column=1, sticky="e")
        self.chat_message = tk.StringVar(value=_CHAT_BOUNDARY)
        ttk.Label(frame, textvariable=self.chat_message,
                  wraplength=480, justify="left", style="ProjectPaper.TLabel").grid(row=1, column=0, sticky="ew")
        self.notes_empty = ttk.Frame(frame, style="ProjectCard.TFrame", padding="12p")
        self.notes_empty.columnconfigure(0, weight=1)
        self.empty_title = tk.StringVar()
        self.empty_description = tk.StringVar()
        ttk.Label(self.notes_empty, textvariable=self.empty_title, style="ProjectCardTitle.TLabel").grid(sticky="w")
        ttk.Label(self.notes_empty, textvariable=self.empty_description, wraplength=360,
                  justify="left", style="ProjectCard.TLabel").grid(row=1, sticky="ew", pady=6)
        self.first_note = ttk.Button(self.notes_empty, text="Новая группа записей", style="ProjectPrimary.TButton",
                                     command=self.new_conversation)
        self.first_note.grid(row=2, sticky="w")

        self.notes_content = ttk.Frame(frame, style="ProjectPaper.TFrame")
        self.notes_content.columnconfigure(0, weight=1)
        self.notes_content.rowconfigure(0, weight=1)
        self._build_history(tk, ttk, self.notes_content)
        self._build_composer(tk, ttk, self.notes_content)
        self._build_chat_action(tk, ttk, frame)
        frame.bind("<Configure>", lambda event: self._wrap_center(title, event.width))

    def _build_history(self, tk, ttk, parent) -> None:
        self.notes_history = ttk.Frame(parent, style="ProjectCard.TFrame", padding="12p")
        self.notes_history.columnconfigure(0, weight=1)
        self.notes_history.rowconfigure(2, weight=1)
        ttk.Label(self.notes_history, text="Сохранённое", style="ProjectCardTitle.TLabel").grid(sticky="w")
        pages = ttk.Frame(self.notes_history, style="ProjectCard.TFrame")
        pages.grid(row=1, column=0, sticky="ew", pady=(4, 4))
        self.older = ttk.Button(pages, text="Ранее", command=self.older_messages)
        self.older.grid(row=0, column=0, sticky="w")
        self.latest = ttk.Button(pages, text="Последние", command=self.latest_messages)
        self.latest.grid(row=0, column=1, padx=6, sticky="w")
        history_frame = ttk.Frame(self.notes_history, style="ProjectCard.TFrame")
        history_frame.grid(row=2, column=0, sticky="nsew")
        self.history = _scrolled_text(tk, ttk, history_frame, width=1, height=8)
        self.history.tag_configure("sender", font="TkHeadingFont", spacing1=10, spacing3=4)
        self.history.tag_configure("body", spacing3=12)
        ttk.Button(self.notes_history, text="Перейти к плану задач", command=partial(self.open_section, "plan")).grid(
            row=3, sticky="w", pady=4)

    def _build_composer(self, tk, ttk, parent) -> None:
        card = ttk.Frame(parent, style="ProjectCard.TFrame", padding="12p")
        card.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        card.columnconfigure(0, weight=1)
        ttk.Label(card, textvariable=self.heading, style="ProjectCardTitle.TLabel", justify="left").grid(sticky="w")
        ttk.Label(card, text="Ваш текст для себя или будущего поручения", style="ProjectCard.TLabel").grid(
            row=1, sticky="w", pady=4)
        input_frame = ttk.Frame(card)
        input_frame.grid(row=2, column=0, sticky="nsew")
        self.composer = _scrolled_text(tk, ttk, input_frame, width=1, height=5)
        self.composer.bind("<Tab>", lambda event: self._focus(event, forward=True))
        self.composer.bind("<Shift-Tab>", lambda event: self._focus(event, forward=False))
        ttk.Label(card, text="Ничего не отправляется и задачи не создаются. Не вводите пароли и ключи.",
                  wraplength=420, style="ProjectCard.TLabel", justify="left").grid(row=3, sticky="ew", pady=6)
        actions = ttk.Frame(card, style="ProjectCard.TFrame")
        actions.grid(row=4, column=0, sticky="ew")
        self.save_button = ttk.Button(actions, text="Сохранить локально", style="ProjectPrimary.TButton", command=self.save)
        self.save_button.grid(row=0, column=0, sticky="w")
        self.copy_button = ttk.Button(actions, text="Копировать текст", command=self.copy)
        self.copy_button.grid(row=0, column=1, sticky="w", padx=8)

    def _layout_notes(self) -> None:
        in_chat = self.section == "chat"
        self.records_title.set(_SECTIONS["chat" if in_chat else "notes"])
        if in_chat:
            self.chat_action_card.grid(row=3, column=0, columnspan=2, sticky="ew", pady=8)
        else:
            self.chat_action_card.grid_remove()
        if self.conversation_id is None:
            self.notes_content.grid_remove()
            self.notes_empty.grid(row=2, column=0, columnspan=2, sticky="ew", pady=8)
            self.empty_title.set("Продолжите запись" if self.conversations else "Первая запись")
            self.empty_description.set(
                "Выберите сохранённую группу, чтобы посмотреть старую историю." if not self.available else
                "Выберите группу записей слева или начните новую." if self.conversations else
                "Запишите мысль, чтобы завтра к ней вернуться. План и модель для этого не нужны.")
        else:
            self.notes_empty.grid_remove()
            self.notes_content.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=8)
        if self.history_page.items or (self.conversation_id is not None and not self.new):
            self.notes_history.grid(row=0, column=0, sticky="nsew")
        else:
            self.notes_history.grid_remove()

    def _build_dashboard(self, tk, ttk, frame) -> None:
        frame.columnconfigure(0, weight=1)
        self.next_action = tk.StringVar()
        self.plan_summary = tk.StringVar()
        ttk.Label(frame, text="Рабочая область", style="ProjectTitle.TLabel").grid(sticky="w")
        card = ttk.Frame(frame, style="ProjectCard.TFrame", padding="12p")
        card.grid(row=1, column=0, sticky="ew", pady=(8, 12))
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="Что можно сделать дальше", style="ProjectCardTitle.TLabel").grid(sticky="w")
        message = ttk.Label(card, textvariable=self.next_action, style="ProjectCard.TLabel", wraplength=420,
                            justify="left")
        message.grid(row=1, column=0, sticky="ew", pady=6)
        self.work_plan = ttk.Button(card, text="Создать или открыть план", style="ProjectPrimary.TButton",
                                    command=partial(self.open_section, "plan"))
        self.work_plan.grid(row=2, column=0, sticky="w")
        self.work_automation = ttk.Button(card, text="Визуальная схема (черновик)",
                                          command=partial(self.open_automation, tk, ttk))
        self.work_automation.grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.work_history = ttk.Button(card, text="История проекта", command=partial(self.open_project_history, tk, ttk))
        self.work_history.grid(row=4, column=0, sticky="w", pady=(6, 0))
        self.feature_planning_buttons = [self.work_plan, self.work_automation]
        message.bind("<Configure>", lambda event: message.configure(wraplength=max(1, event.width)))
        self.feature_grid = ttk.Frame(frame, style="ProjectPaper.TFrame")
        self.feature_grid.grid(row=2, column=0, sticky="ew")
        self.feature_cards = []
        descriptions = (
            ("chat", "Локальные черновики и явная сверка плана. ИИ не подключён."),
            ("notes", "Идеи и тексты для ручной передачи, отдельно от плана."),
            ("plan", ""),
            ("review", "Подтверждения и приёмка относятся к конкретному плану и задаче."),
        )
        for key, text in descriptions:
            panel = ttk.Frame(self.feature_grid, style="ProjectCard.TFrame", padding="12p")
            panel.columnconfigure(0, weight=1)
            ttk.Label(panel, text=_SECTIONS[key], style="ProjectCardTitle.TLabel").grid(sticky="w")
            if text:
                hint_button(tk, ttk, panel, self.root, _SECTIONS[key], text).grid(row=0, column=1, sticky="e")
            kwargs = {"textvariable": self.plan_summary} if key == "plan" else {"text": text}
            description = ttk.Label(panel, style="ProjectCard.TLabel", justify="left", wraplength=210, **kwargs)
            description.grid(row=1, column=0, sticky="ew", pady=6)
            description.bind("<Configure>", lambda event, field=description:
                             field.configure(wraplength=max(1, event.width)))
            button = ttk.Button(panel, text="Открыть", command=partial(self.open_section, key))
            button.grid(row=2, column=0, sticky="w")
            if key in ("plan", "review"):
                self.feature_planning_buttons.append(button)
            self.feature_cards.append(panel)
        self._layout_features()

    def _automation_closed(self) -> None:
        self.automation_editor = None

    def open_automation(self, tk, ttk) -> None:
        project, store = self.project, self.store
        if project is None or store is None or not self.available or self._busy or self.tasks.editor is not None:
            return
        if self.automation_editor is not None:
            self.automation_editor.focus()
            return
        self.automation_editor = AutomationEditorWindow(
            tk, ttk, self.root, project, store.directory, start=self._start,
            current=lambda: self.project == project and self.store is store and self.available,
            ready=lambda: not self._busy and self.tasks.editor is None,
            changed=self._refresh, closed=self._automation_closed,
        )

    def _history_closed(self) -> None:
        self.history_window = None

    def open_project_history(self, tk, ttk) -> None:
        project, store = self.project, self.store
        if project is None or store is None or self._busy or self.tasks.editor is not None:
            return
        if self.history_window is not None:
            self.history_window.focus()
            return
        self.history_window = ProjectHistoryWindow(
            tk, ttk, self.root, project, store, start=self._start,
            current=lambda: self.project == project and self.store is store,
            ready=lambda: not self._busy and self.tasks.editor is None,
            changed=self._refresh, closed=self._history_closed,
            selected_plan=lambda: self.tasks.observation,
        )

    def _allow_automation_leave(self) -> bool:
        return self.automation_editor is None or self.automation_editor.can_leave()

    def _layout_route_cards(self, event) -> None:
        self._layout_features(event)
        self.tasks.layout_for_width(event.width)

    def _layout_features(self, event=None) -> None:
        wide = event is not None and event.width >= self.root.winfo_fpixels("435p")
        self.feature_grid.columnconfigure(0, weight=1)
        self.feature_grid.columnconfigure(1, weight=int(wide))
        for index, card in enumerate(self.feature_cards):
            card.grid(row=index // 2 if wide else index, column=index % 2 if wide else 0,
                      sticky="nsew", padx=4, pady=4)

    def _build_chat_action(self, tk, ttk, frame) -> None:
        self.chat_action_card = ttk.Frame(frame, style="ProjectCard.TFrame", padding="12p")
        self.chat_action_card.columnconfigure(0, weight=1)
        ttk.Label(self.chat_action_card, text="Локальное действие · не ответ ИИ", style="ProjectCardTitle.TLabel").grid(sticky="w")
        self.chat_plan_button = ttk.Button(self.chat_action_card, text="Открыть/сверить локальный план…",
                                           command=self.observe_chat_plan)
        self.chat_plan_button.grid(row=1, sticky="w", pady=4)
        self.chat_plan_status = tk.StringVar(value=_CHAT_EMPTY)
        self.chat_result_label = ttk.Label(self.chat_action_card, textvariable=self.chat_plan_status,
                                           style="ProjectCard.TLabel", justify="left", wraplength=420)
        self.chat_result_label.grid(row=2, sticky="ew")
        links_actions = ttk.Frame(self.chat_action_card, style="ProjectCard.TFrame")
        links_actions.grid(row=3, sticky="w", pady=(10, 4))
        self.chat_links_button = ttk.Button(links_actions, text="Связи функции…", command=self.observe_chat_links)
        self.chat_links_button.grid(row=0, column=0, sticky="w")
        self.chat_effective_button = ttk.Button(links_actions, text="С проверкой привязок…",
                                                command=partial(self.observe_chat_links, effective=True))
        self.chat_effective_button.grid(row=0, column=1, sticky="w", padx=4)
        self.chat_links_next = ttk.Button(links_actions, text="Следующие связи отчёта", command=self.continue_chat_links)
        self.chat_links_next.grid(row=1, column=0, sticky="w", pady=2)
        self.chat_links_status = tk.StringVar(value=_LINKS_EMPTY)
        self.chat_links_label = ttk.Label(self.chat_action_card, textvariable=self.chat_links_status,
                                          style="ProjectCard.TLabel", justify="left", wraplength=420)
        self.chat_links_label.grid(row=4, sticky="ew")
        self.map_panel = ProjectMapPanel(tk, ttk, self.chat_action_card, self)

    def _pick_dependency_links(self, project: Project) -> DependencyLinksRequest | None:
        from tkinter import filedialog, simpledialog

        file = filedialog.askopenfilename(parent=self.root, title="Выберите отчёт из личной папки карты",
                                          filetypes=(("Отчёт карты JSON", "dependency-report-*.json"),))
        if not file:
            return None
        values = []
        for title, prompt in (("SHA-256 отчёта", "Введите точный SHA-256 из сводки карты."),
                              ("Дерево Git", "Введите точный tree из сводки карты."),
                              ("Путь", "Точный относительный путь Python в карте, например pkg/use.py."),
                              ("Функция", "Точное локальное имя из карты, например wrapper или Class.method.")):
            value = simpledialog.askstring(title, prompt, parent=self.root)
            if value is None:
                return None
            values.append(value)
        pin, tree, path, symbol = values
        return DependencyLinksRequest(project.path, str(Path(file).parent), tree, file, pin, path, symbol, project=project)

    def _links_current(self, token: int, scope: tuple[Project, str]) -> bool:
        return (token == self._links_sequence and scope == self._links_scope and scope == self._chat_context()
                and self.section == "chat" and not self._index and self.available)

    def observe_chat_links(self, *, effective: bool = False) -> None:
        scope = self._chat_context()
        if (scope is None or self.section != "chat" or self._index or self._busy
                or not self.available or self.tasks.editor is not None):
            return
        self._links_sequence += 1
        token = self._links_sequence
        self._links_scope = scope
        self._links_request, self._links_next, self._links_text = None, None, ""
        self.chat_links_next.grid_remove()
        self.chat_links_status.set("Выберите точный локальный отчёт и закреплённые входы…")
        try:
            request = self.choose_dependency_links(scope[0])
        except Exception:  # noqa: BLE001 - picker failures do not expose local paths.
            if self._links_current(token, scope):
                self.chat_links_status.set("RECHECK: выбор отчёта не подтверждён.")
            return
        if not self._links_current(token, scope) or self._busy or self.tasks.editor is not None:
            return
        if request is None:
            self.chat_links_status.set("Выбор отменён. Чтение не выполнено.")
            return
        if request.project != scope[0] or request.repository != scope[0].path:
            self.chat_links_status.set("RECHECK: выбран другой проект.")
            return
        self.chat_links_status.set("Читаю закреплённый отчёт…")
        self._read_chat_links(replace(request, effective=True) if effective else request, token, scope)

    def _read_chat_links(self, request: DependencyLinksRequest, token: int, scope: tuple[Project, str]) -> None:
        cancel = Event()
        self._links_cancel = cancel
        self._start(partial(run_operation, OPERATION, request, cancel=cancel), partial(self._chat_links_observed, token, scope, request),
                    failure=partial(self._chat_links_failed, token, scope))

    def continue_chat_links(self) -> None:
        scope = self._links_scope
        if (scope is None or not self._links_current(self._links_sequence, scope) or self._busy
                or self.tasks.editor is not None or self._links_request is None or self._links_next is None):
            return
        self._links_sequence += 1
        request = replace(self._links_request, continuation=self._links_next)
        self._read_chat_links(request, self._links_sequence, scope)

    def _chat_links_observed(self, token: int, scope: tuple[Project, str], request: DependencyLinksRequest,
                             result: dict[str, object]) -> None:
        if self._links_current(token, scope):
            self._links_cancel = None
            if request.continuation is not None and result.get("status") == "recheck":
                self._chat_links_failed(token, scope, "")
                return
            page = result.get("page")
            following = page.get("next") if isinstance(page, dict) else None
            self._links_request = request if result.get("status") in ("observed", "incomplete") else None
            self._links_next = following if self._links_request is not None and isinstance(following, str) else None
            status = {"observed": "Закреплённое наблюдение", "incomplete": "Неполное наблюдение", "recheck": "RECHECK: не подтверждено"}
            text = status.get(str(result.get("status")), "RECHECK: не подтверждено")
            if result.get("connection_status") == "no_recorded_connections_in_scope":
                text += " · В данной выборке связи не записаны; это не доказывает их отсутствие."
            self._links_text = (text + "\nНе ответ ИИ, не разрешение запуска.\n"
                                + json.dumps(result, ensure_ascii=False, indent=1))
            self.chat_links_status.set(self._links_text)
        self._refresh()

    def _chat_links_failed(self, token: int, scope: tuple[Project, str], _message: str) -> None:
        if self._links_current(token, scope):
            self._links_cancel = None
            prefix = self._links_text + "\n" if self._links_text else ""
            self.chat_links_status.set(prefix + "RECHECK: чтение отчёта не подтверждено.")
        self._refresh()

    def _chat_context(self) -> tuple[Project, str] | None:
        if self.project is None or self.conversation_id is None:
            return None
        return self.project, self.conversation_id

    def observe_chat_plan(self) -> None:
        scope = self._chat_context()
        if (scope is None or self.section != "chat" or self._index or self._busy
                or not self.available or self.tasks.editor is not None):
            return
        self._chat_sequence += 1
        self._chat_scope, self._chat_snapshot = scope, None
        self.chat_plan_status.set("Читаю локальный снимок…")
        complete = partial(self._chat_plan_observed, self._chat_sequence, scope)
        if self.tasks.plan_path is None:
            started = self.tasks.choose_plan(observed=complete)
        else:
            started = self.tasks.refresh_plan(observed=complete)
        if not started and self._chat_scope == scope:
            self.chat_plan_status.set("Выбор плана не подтверждён: отменён или недоступен. Чтение не выполнено.")

    def _chat_plan_observed(self, token: int, scope: tuple[Project, str],
                            plan: PlanObservation | None, message: str) -> None:
        if (token != self._chat_sequence or scope != self._chat_scope or scope != self._chat_context()
                or self.section != "chat" or self._index or not self.available):
            return
        if plan is None or self.tasks.observation is not plan or plan.project_id != scope[0].id:
            self.chat_plan_status.set("RECHECK: " + message.removeprefix("RECHECK: "))
            return
        task = next((item for item in plan.tasks if item.id == self.tasks.task_id), None)
        self._chat_snapshot = plan, task.id if task else None
        selection = (f"Задача {task.id} · {task.action} ({task.reason})\n{task.explanation}"
                     if task else "Задача не выбрана.")
        self.chat_plan_status.set(
            f"Локальный снимок на {self._time(plan.observed_at)} · текущие изменения не отслеживаются.\n"
            f"Файл: {plan.relative_path}\nSHA-256: {plan.digest}\nЗадач: {len(plan.tasks)}\n{selection}\n"
            "Запуск, проверки и приёмка не разрешены этим наблюдением. Сверьте заново при изменении плана.")

    def _refresh_chat_plan(self) -> None:
        if self._chat_scope is not None and self._chat_scope != self._chat_context():
            self._chat_scope = None
            self._chat_snapshot = None
            self._chat_sequence += 1
            self.chat_plan_status.set(_CHAT_EMPTY)
        elif self._chat_snapshot is not None:
            plan, task_id = self._chat_snapshot
            if not self.available or self.tasks.observation is not plan or self.tasks.task_id != task_id:
                self._chat_snapshot = None
                self.chat_plan_status.set("Прежний снимок устарел относительно выбранного плана или задачи. Сверьте заново.")
        if self._links_scope is not None and (self._links_scope != self._chat_context() or not self.available):
            self._links_scope = None
            self._links_sequence += 1
            if self._links_cancel is not None:
                self._links_cancel.set()
                self._links_cancel = None
            self._links_request, self._links_next, self._links_text = None, None, ""
            self.chat_links_status.set(_LINKS_EMPTY)

    def _update_dashboard(self) -> None:
        plan = self.tasks.observation
        task = next((item for item in plan.tasks if item.id == self.tasks.task_id), None) if plan is not None else None
        if not self.available:
            text = "Папка недоступна или заменена. Старая история только для чтения."
        elif plan is None:
            text = "Создайте или откройте план. Если пока есть только идея, запишите её в заметках."
        elif task is None:
            text = "Выберите задачу плана."
        else:
            text = "Выбрана задача. Посмотрите условия подготовки и подтверждения; выбор не означает допуск."
            if task.dependencies:
                text += " Предшественники по выбранному снимку: " + ", ".join(task.dependencies) + "."
        self.next_action.set(text)
        for button in self.feature_planning_buttons:
            button.configure(state="normal" if self.available and not self._busy else "disabled")
        self.work_history.configure(state="normal" if self.store is not None and self.project is not None
                                    and not self._busy and self.tasks.editor is None else "disabled")
        self.plan_summary.set("План не открыт" if plan is None else
                              f"{plan.logical_project} · {len(plan.tasks)} задач\n" +
                              (f"{task.id} · {task.goal}" if task else "Задача не выбрана"))

    def _build_welcome(self, tk, ttk) -> None:
        self.welcome, area, canvas = scroll_surface(tk, ttk, self.center)
        self.welcome.grid(row=0, column=0, sticky="nsew")
        area.columnconfigure(0, weight=1)
        card = ttk.Frame(area, padding="18p", style="ProjectCard.TFrame")
        card.grid(row=0, column=0, pady="30p", padx="12p", sticky="n")
        card.columnconfigure(0, weight=1)
        heading = ttk.Label(card, text="Откройте рабочее пространство проекта", wraplength=420,
                            style="ProjectHero.TLabel")
        heading.grid(sticky="w")
        help_text = ttk.Label(card, justify="left", style="ProjectCard.TLabel",
                              text="Выберите папку на компьютере. Внутри проекта будут свои чат, заметки, план, проверки и лимиты.")
        help_text.grid(row=1, column=0, sticky="ew", pady=(6, 12))
        self.start_button = ttk.Button(card, text="Выбрать папку проекта…", style="ProjectPrimary.TButton",
                                       command=self.add_folder)
        self.start_button.grid(row=2, column=0, sticky="w")
        note = ttk.Label(card, justify="left", style="ProjectCard.TLabel",
                         text="Регистрируется существующая папка. Исходные файлы не меняются, Git и аккаунт не нужны для первой записи.")
        note.grid(row=3, column=0, sticky="ew", pady=12)
        ttk.Separator(card, orient="horizontal").grid(row=4, column=0, sticky="ew")
        ttk.Label(card, text="Пока только идея?", style="ProjectCardTitle.TLabel").grid(row=5, column=0, sticky="w", pady=8)
        idea = ttk.Label(card, justify="left", style="ProjectCard.TLabel",
                         text="Создайте обычную папку в Проводнике Windows, затем выберите её здесь. Приложение само папки не создаёт.")
        idea.grid(row=6, column=0, sticky="ew")
        hint_button(tk, ttk, card, self.root, "Как начать с идеи",
                    "Создайте обычную папку, зарегистрируйте её и откройте «Заметки и поручения». Модель не нужна.").grid(
            row=7, column=0, sticky="w", pady=6)
        message = ttk.Label(card, textvariable=self.status, style="ProjectCard.TLabel")
        message.grid(row=8, column=0, sticky="ew", pady=8)

        def wrap(event):
            maximum = round(self.root.winfo_fpixels("480p"))
            for label in (heading, help_text, note, idea, message):
                label.configure(wraplength=min(maximum, max(1, event.width - 80)))

        canvas.bind("<Configure>", wrap, add="+")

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
            (self.project_tree if self.project is not None and not self._index else self.start_button).focus_set()

    def request_navigation(self, action: Callable[[], None]) -> None:
        """Leave personal data only after the existing editor/save guard allows it."""
        self._guard(action)

    def _wrap_center(self, title, width: int) -> None:
        title.configure(wraplength=max(1, width))
        self.chat_result_label.configure(wraplength=max(1, width - 32))
        self.chat_links_label.configure(wraplength=max(1, width - 32))
        self.map_panel.wrap(width)
        self.notice.configure(wraplength=max(1, width))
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
        width = max(1, event.width - self.sidebar.winfo_reqwidth() - 150)
        self.banner.configure(wraplength=width)
        self.notice.configure(wraplength=width)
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
        if not self._inspector_visible or self.project is None or self._index:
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
        if self.map_panel.active:
            self.map_panel.defer_stop(partial(self._guard, action))
            return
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
        if self.map_panel.active:
            self.map_panel.defer_stop(partial(self._close_after_map, close), close=True)
            return False
        if self._busy:
            self.status.set("Дождитесь окончания локальной операции перед закрытием.")
            return False
        if self.tasks.editor is not None:
            self.tasks.editor.request_close(close)
            return False
        if not self._allow_automation_leave():
            return False
        if self.automation_editor is not None:
            self.automation_editor.invalidate()
        if self.history_window is not None:
            self.history_window.invalidate()
        if not self._body() and self.pending is None:
            return True
        self._guard(close)
        return False

    def _close_after_map(self, close: Callable[[], None]) -> None:
        if self.request_close(close):
            close()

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
        if store is None or not self._allow_automation_leave():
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
        context = f" · {project.path}"
        label = f"№{project.seq} {title}{context}"
        self.project_tree.insert("", "end", iid=project.id, text=label)
        required = int(self.root.tk.call("font", "measure", "TkDefaultFont", label)) + 40
        self._project_column_width = max(self._project_column_width, required)
        self.project_tree.column("#0", width=self._project_column_width, stretch=False)

    def _show_projects(self, page: Page[Project], *, append: bool = True) -> None:
        if not append:
            self.project_tree.delete(*self.project_tree.get_children())
            self._branch_project = None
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

    @staticmethod
    def _route(section: str) -> str:
        return "section:" + section

    def _active_row(self) -> str:
        if self.project is None or self._index:
            return ""
        if self.section in ("chat", "notes") and self.conversation_id in self.conversations:
            return "note:" + (self.conversation_id or "")
        return self._route(self.section)

    def _select_active_row(self) -> None:
        current = self._active_row()
        if self.project_tree.selection() != ((current,) if current else ()):
            self.project_tree.selection_set(current or ())

    def _show_branch(self) -> None:
        project_id = self.project.id if self.project is not None and not self._index else None
        tree = self.project_tree
        if self._branch_project != project_id:
            if self._branch_project is not None:
                tree.delete(*tree.get_children(self._branch_project))
            self._branch_project = project_id
            if project_id is not None:
                for key, title in _SECTIONS.items():
                    tree.insert(project_id, "end", iid=self._route(key), text=title)
                tree.item(project_id, open=True)
        if project_id is not None:
            self._sync_note_rows()
            tree.item(self._route("notes"), open=self.section in ("chat", "notes"))
        self._select_active_row()

    def _sync_note_rows(self) -> None:
        parent = self._route("notes")
        tree = self.project_tree
        current = set(tree.get_children(parent))
        wanted = {"note:" + key for key in self.conversations}
        if current - wanted:
            tree.delete(*(current - wanted))
        for key, conversation in self.conversations.items():
            row = "note:" + key
            if row not in current:
                tree.insert(parent, "end", iid=row, text=conversation.title)

    def open_index(self) -> None:
        if self.map_panel.active:
            self.map_panel.defer_stop(partial(self._guard, self.open_index))
            return
        self._index = True
        self._render()

    def open_section(self, section: str) -> None:
        if self.project is not None and section in _SECTIONS and (self._index or self.section != section):
            self._guard(partial(self._show_section, section))

    def _show_section(self, section: str) -> None:
        self.section, self._index = section, False
        self.section_scroll.yview_moveto(0)
        self.section_scroll.xview_moveto(0)
        self._render()

    def project_selected(self, _event=None) -> None:
        selected = self.project_tree.selection()
        if not selected or selected[0] == self._active_row():
            return
        row = selected[0]
        self._select_active_row()
        project = self.projects.get(row)
        if project is not None:
            if project == self.project:
                self.open_section("work")
            else:
                self._guard(partial(self._load_project, project))
            return
        if row.startswith("section:"):
            self.open_section(row.removeprefix("section:"))
        elif row.startswith("note:"):
            conversation = self.conversations.get(row.removeprefix("note:"))
            if conversation is not None:
                self._guard(partial(self._load_conversation, conversation))

    def _load_project(self, project: Project) -> None:
        if self.store is not None and self._allow_automation_leave():
            self._start(partial(_select, self.store, project), self._project_loaded)

    def _project_loaded(self, selection: ProjectSelection) -> None:
        if self.automation_editor is not None and (selection.project != self.project or not selection.available):
            self.automation_editor.invalidate()
        if self.history_window is not None and (selection.project != self.project or selection.available != self.available):
            self.history_window.invalidate()
        self.project, self.available = selection.project, selection.available
        self.tasks.bind_project(selection.project)
        self.resources.bind_project(selection.project)
        self.section = "work"
        self._index = False
        self._clear()
        self.conversation_id, self.new = None, False
        self.history_page = Page((), None)
        self._show_conversations(selection.conversations, append=False)
        self.status.set("Выберите раздел проекта." if self.available else
                        "Папка недоступна или заменена. Старая история доступна только для чтения.")
        self._render()

    def _show_conversations(self, page: Page[Conversation], *, append: bool = True) -> None:
        if not append:
            self.conversations.clear()
        for conversation in page.items:
            self.conversations[conversation.id] = conversation
        self.conversation_before = page.next_before
        self._show_branch()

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
        self.section, self._index = ("chat" if self.section == "chat" else "notes"), False
        self.status.set("Группа появится в списке после первого сохранения.")
        self._render()
        self.composer.focus_set()

    def _load_conversation(self, conversation: Conversation) -> None:
        if self.store is not None and self.project is not None:
            self._start(partial(self.store.messages, self.project.id, conversation.id),
                        partial(self._conversation_loaded, conversation.id))

    def _conversation_loaded(self, conversation_id: str, page: Page[Draft]) -> None:
        self._clear()
        self.conversation_id, self.new = conversation_id, False
        self.history_page = page
        self.section, self._index = ("chat" if self.section == "chat" else "notes"), False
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
        self.heading.set("Новая запись" if self.new else "Дополнить запись · " + label)
        self._layout_notes()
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
        selected = self.project is not None and not self._index
        if selected and self.project is not None:
            access = "При выборе папка доступна" if self.available else "Папка недоступна или заменена · только для чтения"
            name = Path(self.project.path).name or self.project.path
            self.location.set(f"Мои проекты / {_SECTIONS[self.section]}\n№{self.project.seq} {name} · {access}\n{self.project.path}")
        for widget in (self.sections, self.context_header):
            if selected:
                widget.grid()
            else:
                widget.grid_remove()
        if selected:
            self.welcome.grid_remove()
            page = self.pages[self.section]
            for key, child in self.pages.items():
                if child is not page:
                    child.grid_remove()
            page.grid(row=0, column=0, sticky="nsew")
            self.tasks.show_review(self.section == "review")
        else:
            self.welcome.grid()
        if selected and self.section in ("chat", "notes"):
            self.groups.grid()
        else:
            self.groups.grid_remove()
        self.sidebar.grid()
        self._show_branch()
        self._layout_inspector()

    def _refresh(self) -> None:
        worker_ready = self.store is not None and not self._busy
        ready = worker_ready and self.tasks.editor is None
        editing = ready and self.project is not None and self.conversation_id is not None and self.available
        states = (
            (self.start_button, ready), (self.add, ready), (self.retry_open, not self._busy and self.store is None),
            (self.new_button, ready and self.project is not None and self.available),
            (self.first_note, ready and self.project is not None and self.available),
            (self.more_projects, ready and self.project_before is not None),
            (self.more_conversations, ready and self.conversation_before is not None),
            (self.older, ready and self.history_page.next_before is not None),
            (self.latest, ready and self.conversation_id is not None and not self.new),
            (self.save_button, editing or (ready and self.pending is not None)),
            (self.copy_button, ready and self.conversation_id is not None),
            (self.chat_plan_button, editing and self.section == "chat" and not self._index),
            (self.chat_links_button, editing and self.section == "chat" and not self._index),
            (self.chat_effective_button, editing and self.section == "chat" and not self._index),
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
        self.tasks.refresh(worker_ready and self.available)
        self.resources.refresh(ready and self.available)
        self._refresh_chat_plan()
        if self._links_next is not None and self._links_scope == self._chat_context():
            self.chat_links_next.grid()
            self.chat_links_next.configure(state="normal" if editing and self.section == "chat" and not self._index else "disabled")
        else:
            self.chat_links_next.grid_remove()
        self.map_panel.refresh(ready)
        self._update_dashboard()
        if self.automation_editor is not None:
            self.automation_editor.refresh()
        if self.history_window is not None:
            self.history_window.refresh()
