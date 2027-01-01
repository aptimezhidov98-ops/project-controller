"""Model for a beginner's read-only check of one public GitHub target."""

import re
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote

from .github import (
    GitHubBodyError,
    GitHubBodyTooLarge,
    GitHubError,
    GitHubRead,
    GitHubTimeout,
    RateLimited,
    SignInExpired,
    branch_status,
    is_literal_branch_ref,
    pull_request_status,
    read_public_github,
)
from .summary import summarize_runs

_URL = re.compile(
    r"https://github\.com/(?P<repository>[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100})"
    r"(?:/pull/(?P<number>[1-9][0-9]{0,18}))?/?"
)
_SHA = re.compile(r"[0-9a-f]{40}")
_SUMMARIES = {
    "passed": ("Видимые проверки прошли",
               "Найденные запуски завершились успешно. Это не подтверждает, что прошли все обязательные проверки."),
    "failed": ("Есть ошибки в проверках", "GitHub сообщил об ошибке хотя бы в одном найденном запуске."),
    "pending": ("Проверки ещё идут", "Часть проверок выполняется или ожидает запуска. Проверьте позже."),
    "no_runs": ("Запуски проверок не найдены",
                "GitHub пока не показал запусков для этого коммита. Это не означает, что проверки прошли."),
    "inconclusive": ("Результат неясен", "Найденные запуски не дают однозначного результата."),
}


@dataclass(frozen=True)
class CheckView:
    title: str
    message: str
    details: str
    reconnect: bool = False


def require_public_repository(repository: str, read: GitHubRead) -> dict[str, object]:
    """Require exact identity and a confirmed public repository before further reads."""
    data, has_next = read(f"repos/{repository}")
    message = "Public repository identity could not be verified."
    if has_next is not False or not isinstance(data, dict):
        raise GitHubError(message)
    name = data.get("full_name")
    if (not isinstance(name, str) or not name.isascii()
            or name.casefold() != repository.casefold() or data.get("private") is not False):
        raise GitHubError(message)
    return data


def _default_branch(metadata):
    name = metadata.get("default_branch")
    if not isinstance(name, str) or not is_literal_branch_ref(name):
        raise GitHubError("Invalid default branch.")
    try:
        if len(name.encode("utf-8")) > 255:
            raise GitHubError("Invalid default branch.")
    except UnicodeError as error:
        raise GitHubError("Invalid default branch.") from error
    return name


def _branch_report(repository, branch, read):
    record, has_next = read(f"repos/{repository}/branches/{quote(branch, safe='')}")
    commit = record.get("commit") if isinstance(record, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if (has_next is not False or not isinstance(sha, str) or not _SHA.fullmatch(sha)
            or record.get("name") != branch):
        raise GitHubError("Default branch identity could not be verified.")
    return branch_status(repository, branch, read, expected_head=sha)


def parse_public_link(text: str):
    """Recognize the same public links for clipboard input and for checks."""
    target = _URL.fullmatch(text.strip())
    if target is None or target["repository"].split("/")[1] in (".", ".."):
        return None
    return target


def check(url: str, *, read=read_public_github) -> CheckView:
    """Check only a supported public target; never send the pasted URL as a request."""
    target = parse_public_link(url)
    if target is None:
        return CheckView("Неподходящая ссылка", "Вставьте ссылку на публичный репозиторий GitHub или его pull request.",
                         "Формат: https://github.com/owner/repo или https://github.com/owner/repo/pull/7")
    repository = target["repository"]
    number = int(target["number"]) if target["number"] is not None else None
    try:
        metadata = require_public_repository(repository, read)
        if number is None:
            branch = _default_branch(metadata)
            report = _branch_report(repository, branch, read)
            # A stable commit on the old branch does not prove it is still the default.
            if _default_branch(require_public_repository(repository, read)) != branch:
                raise GitHubError("The default branch changed during the check.")
            label = "Ветка по умолчанию"
        else:
            report = pull_request_status(repository, number, read)
            label = f"PR №{number}"
    except SignInExpired:
        return CheckView("Подключение GitHub истекло",
                         "Войдите снова или повторите проверку без входа.", "", reconnect=True)
    except RateLimited:
        return CheckView("GitHub ограничил запросы", "Подождите немного и повторите проверку.",
                         "Причина: ограничение запросов GitHub.")
    except GitHubTimeout:
        return CheckView("GitHub не ответил вовремя", "Попробуйте ещё раз позже.",
                         "Причина: превышено время ожидания ответа.")
    except GitHubError as error:
        return _github_error_view(error)

    return _result_view(repository, label, report)


def _github_error_view(error: GitHubError) -> CheckView:
    if isinstance(error, GitHubBodyTooLarge):
        return CheckView("Ответ GitHub слишком большой", "Повторите проверку позже.",
                         "Превышен локальный предел размера ответа. Результат проверок неизвестен.")
    if isinstance(error, GitHubBodyError):
        return CheckView("Ответ GitHub не подтверждён", "Повторите проверку позже.",
                         "Размер или полнота ответа не подтверждены. Результат проверок неизвестен.")
    cause = error.__cause__
    if isinstance(cause, (OSError, HTTPException)) and not isinstance(cause, HTTPError):
        return CheckView("Не удалось связаться с GitHub", "Проверьте интернет и повторите попытку.",
                         "Причина: ошибка сетевого запроса.")
    return CheckView("Не удалось проверить", "Проверьте ссылку и доступность репозитория или попробуйте ещё раз.",
                     "GitHub не подтвердил нужные данные. Результат проверок неизвестен.")


def _result_view(repository: str, label: str, report: dict) -> CheckView:
    runs = report["workflow_runs"]
    summary = summarize_runs(runs)
    title, message = _SUMMARIES[summary]
    details = f"Репозиторий: {repository}\nЦель: {label}\nКоммит: {report['head_sha']}\nЗапусков: {len(runs)}"
    if linkage := report.get("pr_link_uncertainty"):
        if summary != "failed":
            title = "Привязка проверок не подтверждена"
            message = "Показаны только результаты, которые удалось связать с этим PR."
        message += " Некоторые запуски не удалось связать с этим PR. Перепроверьте их на GitHub."
        details += f"\nЗапусков с неясной привязкой: {linkage['ambiguous_runs']}"
    return CheckView(title, message, details)
