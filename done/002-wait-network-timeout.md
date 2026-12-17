# 002. Последний полный отчёт при сетевом тайм-ауте

- Критерии: версия 1. Вход: `main` на `d0faead7bf1552532a816a6b2634bf0cd605abf5`; HEAD очереди перед сдачей: `e1d1534e583af4d7042e8e17411a70ccdec36a18`.
- Результат: локально проверенное предложение, **не опубликованное исправление**. Подготовлено Dot напрямую, без субагентов. PR #11 не относится к исправлению.
- Вердикт: дефект воспроизведён для PR и ветки. Адаптер превращал прямой транспортный `TimeoutError` и обёрнутый `URLError(TimeoutError)` в общий `GitHubError`. Проверка дедлайна после чтения не выполнялась для исключения; CLI возвращала 1 и не показывала последний отчёт.
- Исправление: выделить транспортный тайм-аут как подкласс `GitHubError`, не меняя диагностический текст для обычных сетевых ошибок. Ожидание преобразует только этот подкласс и только при достижении общего дедлайна в существующий `WaitStopped("timeout")`. Отчёт частично полученного опроса не заменяет последний полный. До первого полного снимка CLI возвращает 1; ранний тайм-аут, прочие сетевые ошибки и HTTP-ошибки остаются ошибками. RateLimited и бюджет запросов не менялись.

## Доказательства

- До правки, после добавления регрессий: `python3 -B -m unittest discover -s tests -p test_wait.py -v`; 10 тестов, 3 падающих проверки: PR и ветка возвращали 1 вместо 3, а до первого снимка не различался истёкший дедлайн. Подменены транспорт и монотонные часы, настоящий адаптер и CLI сохранены. Сетевых запросов и реальных задержек нет.
- После правки: те же 10/10; `python3 -B -m unittest discover -s tests -v` — 54/54; `python3 -B -m project_controller --help` и `git diff --check` — успешно. `git apply --check -` отдельно прошёл на чистой копии, извлечённой из `git archive HEAD` входного SHA.
- Добавлены сценарии: тайм-аут точно в срок (PR) и после него (ветка), сохранение прежних SHA и ID вместо данных частичного опроса, код 3 даже при `passed`, остановка без нового запроса, отсутствие первого снимка, ранний транспортный тайм-аут и поздние нетайм-аутные сетевые/HTTP-ошибки. Существующие проверки смены HEAD, лимита запросов, RateLimited и обработки некорректных ответов прошли.
- Самопроверка: diff содержит только `github.py`, `wait.py`, `test_wait.py`. Живой сетевой тайм-аут, Windows и Python 3.10 для патча не проверялись. [CI исходного SHA](https://github.com/aptimezhidov98-ops/project-controller/actions/runs/50103164985) не подтверждает патч. Независимого ревью патча и CI на нём нет; готовность к слиянию не установлена.
- Следующий шаг: отдельное решение о переносе предложения в рабочую ветку и независимом ревью, не в рамках задания 002.

## Кандидат в журнал опыта

Когда адаптер превращает транспортные исключения в один класс, координатор может потерять различие между тайм-аутом операции и общим дедлайном. Доказательство: воспроизведение на входном SHA через подставной транспорт. Проверять прямой и обёрнутый тайм-ауты на обеих сторонах границы времени и сохранение последнего полного снимка. Контрпример: HTTP 503 в момент дедлайна не является транспортным тайм-аутом и должен остаться ошибкой. Урок ограничен случаями, где транспорт действительно сообщает `TimeoutError`.

## Полный применимый патч

```diff
diff --git a/project_controller/github.py b/project_controller/github.py
index 6f4ffe9..d1a1859 100644
--- a/project_controller/github.py
+++ b/project_controller/github.py
@@ -3,7 +3,7 @@
 import json
 import re
 from http.client import HTTPException
-from urllib.error import HTTPError
+from urllib.error import HTTPError, URLError
 from urllib.parse import quote, urlencode
 from urllib.request import Request, urlopen
 
@@ -12,6 +12,10 @@ class GitHubError(Exception):
     """The requested GitHub data could not be verified."""
 
 
+class GitHubTimeout(GitHubError):
+    """The HTTP transport reached its timeout."""
+
+
 class RateLimited(GitHubError):
     def __init__(self, headers):
         super().__init__("GitHub rate limit reached. Try again later.")
@@ -39,7 +43,10 @@ def read_public_github(path, query=None, *, timeout=15):
             raise RateLimited(headers) from error
         raise GitHubError(f"GitHub request failed (HTTP {error.code}).") from error
     except (OSError, HTTPException) as error:
-        raise GitHubError("GitHub network request failed. Try again.") from error
+        # urllib may expose a socket timeout directly or as the reason for URLError.
+        reason = error.reason if isinstance(error, URLError) else error
+        error_type = GitHubTimeout if isinstance(reason, TimeoutError) else GitHubError
+        raise error_type("GitHub network request failed. Try again.") from error
     except ValueError as error:
         raise GitHubError("Invalid JSON in GitHub response.") from error
 
diff --git a/project_controller/wait.py b/project_controller/wait.py
index 74f356e..cdd79a5 100644
--- a/project_controller/wait.py
+++ b/project_controller/wait.py
@@ -3,7 +3,9 @@
 import time
 from functools import partial
 
-from .github import GitHubError, RateLimited, branch_status, pull_request_status, read_public_github
+from .github import (
+    GitHubError, GitHubTimeout, RateLimited, branch_status, pull_request_status, read_public_github,
+)
 
 
 class WaitStopped(Exception):
@@ -52,6 +54,10 @@ def wait_for_report(status, timeout, *, read, clock, sleep, max_requests, initia
                     raise WaitStopped("request_limit") from error
                 sleep(min(retry_delay(error), max(0, deadline - clock())))
                 continue
+            except GitHubTimeout as error:
+                if clock() >= deadline:
+                    raise WaitStopped("timeout") from error
+                raise
             if clock() >= deadline:
                 raise WaitStopped("timeout")
             return response
diff --git a/tests/test_wait.py b/tests/test_wait.py
index b410a41..b207b40 100644
--- a/tests/test_wait.py
+++ b/tests/test_wait.py
@@ -1,14 +1,15 @@
 import io
 import json
 import unittest
-from contextlib import redirect_stdout
+from contextlib import redirect_stderr, redirect_stdout
+from functools import partial
 from unittest.mock import patch
-from urllib.error import HTTPError
+from urllib.error import HTTPError, URLError
 
 from project_controller.__main__ import main
 from project_controller.github import GitHubError
-from project_controller.wait import wait_for_runs
-from test_github import OTHER_HEAD, pull_request, workflow
+from project_controller.wait import wait_for_branch, wait_for_runs
+from test_github import HEAD, OTHER_HEAD, pull_request, workflow
 
 
 class WaitTests(unittest.TestCase):
@@ -74,6 +75,74 @@ class WaitTests(unittest.TestCase):
             self.assertEqual(main(), 3)
         self.assertEqual(json.loads(output.getvalue())["summary"], "no_runs")
 
+    def cli_with_transport_error(self, error, *, failure_time, snapshot=True, branch=False):
+        self.now = 0
+        head = {"name": "main", "commit": {"sha": HEAD}} if branch else pull_request()
+        old_run, new_run = workflow(), workflow(11)
+        if branch:
+            old_run = dict(old_run, event="push", head_branch="main")
+            new_run = dict(new_run, event="push", head_branch="main")
+        responses = [head, {"total_count": 1, "workflow_runs": [old_run]}, head,
+                     head, {"total_count": 1, "workflow_runs": [new_run]}] if snapshot else []
+        responses = iter(responses)
+        failure_starts = []
+
+        def urlopen(request, *, timeout):
+            data = next(responses, None)
+            if data is None:
+                failure_starts.append((self.now, timeout))
+                self.now = failure_time
+                raise error
+            response = io.BytesIO(json.dumps(data).encode())
+            response.headers = {}
+            return response
+
+        args = ["pc", "example/project", "--wait", "--timeout", "25"]
+        args += ["--branch", "main", "--sha", HEAD] if branch else ["7"]
+        function = wait_for_branch if branch else wait_for_runs
+        output, stderr = io.StringIO(), io.StringIO()
+        with patch("sys.argv", args), patch("project_controller.github.urlopen", urlopen), patch(
+            f"project_controller.__main__.{function.__name__}",
+            partial(function, clock=lambda: self.now, sleep=self.sleep),
+        ), redirect_stdout(output), redirect_stderr(stderr):
+            code = main()
+        self.assertEqual(failure_starts, [(20, 5)] if snapshot else [(0, 15)])
+        return code, output.getvalue(), stderr.getvalue()
+
+    def test_transport_timeout_preserves_only_last_complete_snapshot(self):
+        for branch, failure_time, error in (
+            (False, 25, TimeoutError("read timed out")),
+            (True, 26, URLError(TimeoutError("connect timed out"))),
+        ):
+            with self.subTest(branch=branch, failure_time=failure_time):
+                code, output, stderr = self.cli_with_transport_error(
+                    error, failure_time=failure_time, branch=branch)
+                self.assertEqual(code, 3, stderr)
+                self.assertEqual(stderr, "")
+                report = json.loads(output)
+                self.assertEqual((report["head_sha"], report["wait_reason"], report["summary"]),
+                                 (HEAD, "timeout", "passed"))
+                self.assertEqual([run["id"] for run in report["workflow_runs"]], [10])
+
+    def test_transport_timeout_before_first_snapshot_is_error(self):
+        code, output, stderr = self.cli_with_transport_error(
+            TimeoutError("read timed out"), failure_time=25, snapshot=False)
+        self.assertEqual((code, output), (1, ""))
+        self.assertIn("before first report (timeout)", stderr)
+
+    def test_early_timeout_and_late_nontimeout_remain_errors(self):
+        cases = [
+            (TimeoutError("read timed out"), 24, "network request failed"),
+            (URLError(OSError("connection reset")), 25, "network request failed"),
+            (HTTPError("url", 503, "busy", {}, None), 25, "HTTP 503"),
+        ]
+        for error, failure_time, message in cases:
+            with self.subTest(error=error, failure_time=failure_time):
+                code, output, stderr = self.cli_with_transport_error(
+                    error, failure_time=failure_time)
+                self.assertEqual((code, output), (1, ""))
+                self.assertIn(message, stderr)
+
     def test_server_delay_cannot_exceed_budget(self):
         error = HTTPError("url", 429, "busy", {"Retry-After": "45"}, None)
         with patch("project_controller.github.urlopen", side_effect=error) as request:
```
