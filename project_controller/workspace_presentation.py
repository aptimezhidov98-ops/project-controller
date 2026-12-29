"""Workspace presentation helpers; no project reads or admission decisions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .import_rule import OriginalIssue



_QUALITY_ISSUES = {
    "unsupported_source": "Неподдерживаемый формат исходника.",
    "source_too_complex": "Достигнут предел сложности разбора.",
    "unparseable_source": "Исходник не удалось разобрать.",
    "relative_import_unresolved": "Относительный импорт не разрешён.",
    "dynamic_import_unresolved": "Динамический импорт не разрешён.",
    "wildcard_import_unresolved": "Импорт * не удалось разрешить.",
}


def quality_issue_text(code: str) -> str:
    return _QUALITY_ISSUES.get(code, "Сведения неполны.")


def original_applicability_lines(issues: Sequence[OriginalIssue] | None) -> list[str]:
    if issues is None:
        return ["Проверка применимости исходной версии отложена до закрепления базового коммита."]
    lines = [f"{issue['file']} · исходная версия (original): {quality_issue_text(issue['code'])} ({issue['code']})"
             for issue in issues]
    if lines:
        lines.append("Перепроверьте закреплённый исходник перед выдачей работы.")
    return lines


def scroll_surface(tk, ttk, parent):
    """Allow a narrow or short window to reach all content without changing views."""
    outer = ttk.Frame(parent, style="ProjectPaper.TFrame")
    outer.columnconfigure(0, weight=1)
    outer.rowconfigure(0, weight=1)
    canvas = tk.Canvas(outer, background="#f7f8fa", borderwidth=0, highlightthickness=0, width=1, height=1)
    canvas.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal = ttk.Scrollbar(outer, orient="horizontal", command=canvas.xview)
    horizontal.grid(row=1, column=0, sticky="ew")
    canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    body = ttk.Frame(canvas, style="ProjectPaper.TFrame")
    window = canvas.create_window((0, 0), window=body, anchor="nw")

    def fit(_event=None):
        width = max(canvas.winfo_width(), body.winfo_reqwidth())
        height = max(canvas.winfo_height(), body.winfo_reqheight())
        canvas.itemconfigure(window, width=width, height=height)
        canvas.configure(scrollregion=(0, 0, width, height))

    body.bind("<Configure>", fit)
    canvas.bind("<Configure>", fit)
    return outer, body, canvas


def compiler_requirement_lines(target: object, observed: object) -> tuple[str, ...]:
    """The selected compiler is a declared exact target, not a result or execution."""
    lines = ("Требуемый компилятор: " + (target if isinstance(target, str) else "не подтверждён"),
             "Локальный компилятор: " + (observed if isinstance(observed, str) else "не подтверждён"),
             "Проверка компиляции только результата, без исполнения; ограниченный разбор Python 3.10.")
    return (*lines, "Версия не подтверждена: перед выдачей работы потребуется перепроверка.") if (
        target is None or target != observed) else lines


def compilation_observation_text(compilation: dict) -> str:
    status = {"compiled": "подтверждена без исполнения", "failed": "ошибка компиляции",
              "unverified": "не подтверждена"}
    reason = {"compile_syntax_error": "синтаксическая ошибка компилятора",
              "python_version_mismatch": "не совпадает точная версия CPython",
              "candidate_ast_unavailable": "ограниченный разбор результата не подтверждён",
              "compiler_unconfirmed": "компилятор не дал подтверждённого результата",
              "not_selected": "файл не выбран", "change_unverified": "изменение не подтверждено",
              "blob_unverified": "байты не подтверждены"}
    text = "Компиляция: " + status.get(compilation.get("status", ""), "не подтверждена")
    detail = reason.get(compilation.get("reason", ""))
    return text if detail is None else text + " — " + detail


def hint_button(tk, ttk, parent, root, title: str, explanation: str):
    """Show the same explanation with pointer, focus or an explicit action."""
    from tkinter import messagebox

    tip = None

    def close(_event=None):
        nonlocal tip
        if tip is not None:
            if tip.winfo_exists():
                tip.destroy()
            tip = None

    def show(_event=None):
        nonlocal tip
        if tip is not None or not button.winfo_ismapped():
            return
        tip = tk.Toplevel(root)
        tip.wm_overrideredirect(True)
        ttk.Label(tip, text=explanation, wraplength=320, padding=8, justify="left").grid(sticky="ew")
        x = button.winfo_rootx()
        y = button.winfo_rooty() + button.winfo_height()
        tip.geometry(f"{x:+d}{y:+d}")

    def explain(_event=None):
        close()
        messagebox.showinfo(title, explanation, parent=root)
        return "break"

    def escape(_event=None):
        close()
        return "break"

    button = ttk.Button(parent, text="?", width=3, takefocus=True, command=explain)
    for event in ("<Enter>", "<FocusIn>"):
        button.bind(event, show)
    for event in ("<Leave>", "<FocusOut>", "<Unmap>", "<Destroy>"):
        button.bind(event, close)
    button.bind("<Escape>", escape)
    button.bind("<Return>", explain)
    return button
