"""One private, offline beginner rehearsal. This screen never connects an executor."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rehearse_codex_receipt import EXAMPLE_REQUEST, replay  # noqa: E402
from rehearse_coordinator_restart import (  # noqa: E402
    SIMULATION_BUDGET_LIMIT,
    Fixture,
    simulation_units,
)

from project_controller.codex_probe_transport import bounded_output  # noqa: E402
from project_controller.json_input import decode_local_json  # noqa: E402
from project_controller.practice_launcher import practice_environment  # noqa: E402

_SCRIPT = Path(__file__).with_name("rehearse_coordinator_restart.py").resolve()
_TITLES = {"A": "A · Проверить учебное изменение", "D": "D · Проверить независимый пример"}
_REVISION = re.compile(r"[0-9a-f]{64}")
_REPORT_LIMIT = 8192
_SAFETY = "Только учебные данные. Без интернета, GitHub, нейросетей и оплаты."


@dataclass(frozen=True)
class Preview:
    project: str
    title: str
    recipient: str
    data: str
    budget: str


@dataclass(frozen=True)
class Outcome:
    status: str
    message: str
    next_step: str
    task: str | None = None
    attempt: str | None = None
    submissions: int | None = None
    sample: str = ""
    revision: str | None = None


_UNKNOWN = Outcome(
    "unknown",
    "Учебный результат не подтверждён. Автоматического повтора не было.",
    "Проверь, что исходная копия приложения доступна, и при необходимости начни новую пробу.",
)


class PracticeSession:
    """The main thread may start one isolated practice attempt per window."""

    def __init__(self) -> None:
        self.task: str | None = None
        self.pending = False

    def start(self, task: str) -> str | None:
        preview_task(task)
        if self.task is not None:
            return None
        self.task = task
        self.pending = True
        return task

    def finish(self) -> None:
        self.pending = False


def preview_task(task: str) -> Preview:
    if task not in _TITLES:
        raise ValueError("Выбери учебную задачу.")
    cost, limit = simulation_units(task), SIMULATION_BUDGET_LIMIT
    return Preview(
        project="Учебный проект",
        title=_TITLES[task],
        recipient="Подставной помощник на этом компьютере",
        data=f"Код задачи {task}, версия учебных данных и номер попытки {task}-1. "
             "Личные файлы, ссылки и токены не передаются.",
        budget=f"{cost} из {limit} условных единиц. Лимит {limit} для задачи, проекта и периода. Реальная оплата: 0.",
    )


def _command(directory: Path, *args: str) -> dict[str, object]:
    response = bounded_output(
        [sys.executable, "-E", "-s", "-B", str(_SCRIPT), "--directory", str(directory), *args],
        cwd=_SCRIPT.parents[1], env=practice_environment(), limit=_REPORT_LIMIT, timeout=30,
    )
    if response.exit_code != 0 or len(response.data) > _REPORT_LIMIT:
        return {}
    # The fixture report has only a flat object and its observed_facts object.
    # Reject contradictions before projecting any fields into the UI receipt.
    report = decode_local_json(response.data, max_depth=2)
    if not isinstance(report, dict) or report.get("authorization") != "not_evaluated":
        return {}
    return report


def _matches(report: dict[str, object], task: str, expected: str) -> bool:
    revision = report.get("revision")
    submissions = report.get("submissions")
    return (report.get("status") == expected and report.get("task") == task
            and report.get("attempt") == f"{task}-1" and type(submissions) is int and submissions == 1
            and isinstance(revision, str) and _REVISION.fullmatch(revision) is not None
            and report.get("authorization") == "not_evaluated")


def run_practice(task: str) -> Outcome:
    """Run the existing coordinator CLI on synthetic data in a new private sandbox."""
    preview_task(task)
    try:
        with tempfile.TemporaryDirectory(prefix="pc-practice-") as root:
            directory = Path(root) / "project"
            ledger = Path(root) / "budget"
            directory.mkdir()
            ledger.mkdir()
            started = _command(directory, "init", "--budget-dir", str(ledger), "--budget-project", "practice")
            if started.get("status") != "initialized":
                return _UNKNOWN
            sent = _command(directory, "submit", task)
            if not _matches(sent, task, "accepted"):
                return _UNKNOWN
            result = _command(directory, "complete", task)
            if not _matches(result, task, "result_received") or result.get("revision") != sent.get("revision"):
                return _UNKNOWN
            with Fixture(directory).candidate(task).open("rb") as stream:
                sample = stream.read(129).decode("utf-8").rstrip("\n")
            if sample != f"import decimal  # fixture {task}":
                return _UNKNOWN
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        return _UNKNOWN
    return Outcome(
        "result_received",
        f"Учебный помощник принял поручение {task}-1 один раз и вернул результат. Результат ещё не проверен.",
        "В этой пробе ревью не выполняется. Для другой пробы открой окно заново.",
        task, f"{task}-1", 1, sample, str(result["revision"]),
    )


def codex_preview() -> Preview:
    return Preview(
        "Учебный проект", "Вычислить 120 × 3", "Имитация ответа. Настоящий Codex не подключён.",
        EXAMPLE_REQUEST, "Расходов нет: ничего не отправляется и не запускается во внешнем сервисе.",
    )


def run_codex_practice(task: str) -> Outcome:
    if task != "A":
        raise ValueError("Для этой пробы доступна одна учебная задача.")
    receipt = replay("completed")
    if receipt.status != "result_received" or receipt.text is None:
        return _UNKNOWN
    return Outcome(
        "result_received",
        "Учебный ответ получен. Результат ещё не проверен.",
        "Настоящий Codex не запускался. Для другой пробы открой окно заново.",
        sample=receipt.text,
    )


def _show_window(*, codex_replay: bool = False) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Project Controller · Имитация ответа Codex" if codex_replay else "Project Controller · Учебная проба")
    root.minsize(500, 485)
    root.columnconfigure(0, weight=1)
    screen = ttk.Frame(root, padding=22)
    screen.grid(sticky="nsew")
    screen.columnconfigure(0, weight=1)

    session = PracticeSession()
    selection = tk.StringVar(value="A")
    plan_text = tk.StringVar()
    run_status = tk.StringVar(value="Готово к запуску")
    message = tk.StringVar(value="Проба не запущена.")
    next_step = tk.StringVar(value="Посмотри, что входит в учебную пробу." if codex_replay else
                             "Выбери задачу и посмотри, что получит помощник.")
    results: SimpleQueue[Outcome] = SimpleQueue()
    runner = run_codex_practice if codex_replay else run_practice
    titles = {"A": codex_preview().title} if codex_replay else _TITLES

    def update_preview() -> None:
        p = codex_preview() if codex_replay else preview_task(selection.get())
        plan_text.set(f"Получатель: {p.recipient}\n\nДанные: {p.data}\n\nБюджет: {p.budget}")

    def poll() -> None:
        try:
            result = results.get_nowait()
        except Empty:
            root.after(100, poll)
            return
        session.finish()
        run_status.set("Проба завершена" if result.status == "result_received" else "Результат не подтверждён")
        suffix = f"\nУчебный фрагмент: {result.sample}" if result.sample else ""
        message.set(result.message + suffix)
        next_step.set(result.next_step)

    def simulate(task: str) -> None:
        results.put(runner(task))

    def start() -> None:
        task = session.start(selection.get())
        if task is None:
            return
        run.state(["disabled"])
        for choice in choices:
            choice.state(["disabled"])
        run_status.set("Проба идёт…")
        message.set("Идёт учебная проба…")
        next_step.set("")
        try:
            Thread(target=simulate, args=(task,), daemon=False).start()
        except RuntimeError:
            results.put(_UNKNOWN)
        root.after(100, poll)

    ttk.Label(screen, text="Учебное поручение", font=("TkDefaultFont", 17, "bold")).grid(sticky="w")
    ttk.Label(screen, text=_SAFETY, wraplength=450).grid(sticky="w", pady=(6, 14))
    ttk.Label(screen, text="1. Проект: Учебный проект").grid(sticky="w", pady=(0, 7))
    ttk.Label(screen, text="2. Выбери задачу").grid(sticky="w")
    choices = [
        ttk.Radiobutton(screen, value=task, variable=selection, text=title, command=update_preview)
        for task, title in titles.items()
    ]
    for choice in choices:
        choice.grid(sticky="w", padx=12)
    ttk.Separator(screen).grid(sticky="ew", pady=(12, 8))
    ttk.Label(screen, text="3. Что произойдёт", font=("TkDefaultFont", 11, "bold")).grid(sticky="w")
    ttk.Label(screen, textvariable=plan_text, wraplength=450, justify="left").grid(sticky="w", pady=(6, 8))
    run_row = ttk.Frame(screen)
    run_row.grid(sticky="w", pady=(0, 12))
    run = ttk.Button(run_row, text="Запустить учебную пробу", command=start)
    run.grid(row=0, column=0)
    ttk.Label(run_row, textvariable=run_status, font=("TkDefaultFont", 10, "bold")).grid(
        row=0, column=1, padx=(12, 0), sticky="w",
    )
    ttk.Label(screen, text="4. Результат и следующий шаг", font=("TkDefaultFont", 11, "bold")).grid(sticky="w")
    ttk.Label(screen, textvariable=message, wraplength=450, justify="left").grid(sticky="w", pady=(4, 4))
    ttk.Label(screen, textvariable=next_step, wraplength=450, justify="left").grid(sticky="w")
    def close() -> None:
        if session.pending:
            next_step.set("Дождись завершения учебной пробы.")
        else:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    update_preview()
    root.mainloop()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--codex-replay", action="store_true", help="show a synthetic Codex reply without connecting")
    mode.add_argument("--describe", action="store_true", help="describe the fixed tasks without launching them")
    mode.add_argument("--run", choices=tuple(_TITLES), help="run one fixed offline practice without a window")
    args = parser.parse_args(argv)
    if args.describe:
        print(json.dumps({"schema_version": 1, "tasks": [
            {"task": task, "units": simulation_units(task), "limit": SIMULATION_BUDGET_LIMIT} for task in _TITLES
        ]}))
    elif args.run:
        outcome = run_practice(args.run)
        print(json.dumps({"schema_version": 1, "authorization": "not_evaluated", "status": outcome.status,
                          "task": outcome.task, "attempt": outcome.attempt, "submissions": outcome.submissions,
                          "revision": outcome.revision, "sample": outcome.sample}))
    else:
        _show_window(codex_replay=args.codex_replay)


if __name__ == "__main__":
    main()
