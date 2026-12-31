"""Actual pinned B22 page boundaries; continuation is a pointer, not evidence."""

import hashlib
import json
import subprocess
import unittest
from dataclasses import replace
from threading import Event

import test_dependency_links as fixture
from test_plan_local import run_cli

from project_controller import dependency_graph, dependency_metadata
from project_controller.dependency_links import OPERATION, run_operation


@unittest.skipUnless(fixture.git_fixture.GIT, "Git is required for pinned dependency links")
class DependencyContinuationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.DependencyLinksTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def _call(self, report, *, path, symbol, continuation=None):
        request = self.fixture.request(report,path=path,symbol=symbol)
        argv = []
        if continuation is not None:
            request = replace(request,continuation=continuation)
            argv += ["--continuation",continuation]
        value = run_operation(OPERATION,request)
        file, pin, tree = report
        rc, output, error = run_cli("dependency-links","--repository",self.fixture.repo.root,
                                    "--state-dir",self.fixture.state,"--tree",tree,
                                    "--report",file,pin,"--path",path,"--symbol",symbol,*argv)
        self.assertEqual((rc,error),(4,""),output)
        self.assertLessEqual(len(output.replace("\n","\r\n").encode("utf-8")),4096)
        self.assertEqual(json.loads(output),value)
        self.assertLessEqual(len(value["links"]),12)
        self.assertEqual(value["omitted_rows"],sum(c["total"]-c["shown"] for c in value["counts"].values()))
        self.assertEqual(len(value["links"]),sum(c["shown"] for c in value["counts"].values()))
        return value

    def _oversized(self):
        # Stage Git blobs directly so a Windows worktree need not materialize
        # a long Cyrillic pathname. All actual report evidence comes from Git.
        long = "/".join(["ж"*85,"ж"*84,"ж"*84])+".py"
        dest = "a"*80+"/"+"b"*73+".py"
        symbol = "f"*160
        module = dest[:-3].replace("/",".")
        raw = f"from {module} import {symbol}\n".encode()
        # Choose a deterministic witness ordering for this exact analyzer;
        # the tests verify the resulting raw report, not a guessed hash order.
        for suffix in range(32):
            data = raw + f"# test fixture {suffix}\n".encode()
            oid = hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()
            long_id = dependency_graph._node({"path":long,"blob":oid},"<module>",None)["id"]
            if long_id[0] < "8":
                break
        self.assertLess(long_id[0],"8")
        short = next(f"pkg/short_{i:02}.py" for i in range(128)
                     if dependency_graph._node({"path":f"pkg/short_{i:02}.py","blob":oid},"<module>",None)["id"] > long_id)
        repo = self.fixture.repo
        for path, content in ((dest, f"def {symbol}():\n    return unknown()\n".encode()), (long,data), (short,data)):
            object_id = subprocess.check_output((fixture.git_fixture.GIT,"-C",str(repo.root),"hash-object","-w","--stdin"),
                                                input=content,timeout=10).decode().strip()
            repo.git("update-index","--add","--cacheinfo",f"100644,{object_id},{path}")
        repo.git("commit","--no-gpg-sign","-qm","pinned oversized row")
        report = self.fixture.report(repo.git("rev-parse","HEAD"),"--focus",dest)
        return report,dest,symbol,long,short

    def test_oversized_cyrillic_row_reports_locator_and_advances_to_fitting_row(self):
        report,path,symbol,long,short = self._oversized()
        raw = report[0].read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),report[1])
        graph = json.loads(raw)
        incident = [e for e in graph["edges"] if e["target"]["path"]==path and e["target"]["name"]==symbol]
        self.assertEqual([e["source"]["path"] for e in incident],[long,short])
        first = self._call(report,path=path,symbol=symbol)
        self.assertEqual(first["counts"]["lexical"],{"total":2,"shown":0})
        self.assertEqual(first["omitted_rows"],2)
        self.assertEqual(first["page"]["offset"],0)
        self.assertEqual(first["page"]["oversized"],{"ordinal":1,"category":"lexical"})
        self.assertEqual(first["page"]["remaining"],1)
        self.assertEqual(first["report_sha256"],report[1])
        next_token = first["page"]["next"]
        second = self._call(report,path=path,symbol=symbol,continuation=next_token)
        self.assertEqual(second["counts"]["lexical"],{"total":2,"shown":1})
        self.assertEqual([e["source"]["path"] for e in second["links"]],[short])
        self.assertEqual(second["omitted_rows"],1)
        self.assertEqual(second["page"],{"offset":1,"remaining":0,"next":None})

    def test_manual_chat_continuation_uses_exact_existing_selection(self):
        from unittest.mock import Mock, patch

        import test_project_workspace as workspace

        for i in range(9):
            self.fixture.repo.put(f"pkg/manual_{i:02}.py",b"from pkg.core import calculate\ndef work():\n    return calculate()\n")
        report = self.fixture.report(self.fixture.repo.commit())
        ui = workspace.WorkspaceViewTests()
        ui.setUp()
        self.addCleanup(ui.doCleanups)
        view = ui.view
        ui.add(self.fixture.repo.root)
        view.open_section("chat")
        view.new_conversation()
        view.choose_dependency_links = Mock(return_value=self.fixture.request(report,path="pkg/core.py",symbol="calculate",project=view.project))
        action = next(c.kwargs["command"] for c in ui.widgets.Button.call_args_list if c.kwargs.get("text")=="Связи функции…")
        action()
        ui.drain()
        following = next(c.kwargs["command"] for c in ui.widgets.Button.call_args_list if c.kwargs.get("text")=="Следующие связи отчёта")
        with patch.object(view.store,"save_draft",side_effect=AssertionError("implicit save")):
            first = view._links_next
            self.assertIsNotNone(first)
            following()
            ui.drain()
        view.choose_dependency_links.assert_called_once()
        self.assertIn(report[1],view.chat_links_status.get())
        self.assertNotEqual(view._links_next,first)
        self.assertEqual(ui.store.conversations(view.project.id).items,())
        view._new_conversation()
        ui.drain()
        self.assertIsNone(view._links_next)
        following()
        self.assertFalse(view._busy)

    def test_continuation_exact_no_duplicates_wrong_scope_and_historical_same_pin(self):
        for i in range(24):
            self.fixture.repo.put(f"pkg/caller_{i:02}.py",b"from pkg.core import calculate\ndef work():\n    return calculate()\n")
        report = self.fixture.report(self.fixture.repo.commit())
        req = self.fixture.request(report,path="pkg/core.py",symbol="calculate")
        value = self._call(report,path=req.path,symbol=req.symbol)
        self.assertEqual(value["counts"]["lexical"]["total"],50)
        self.assertGreater(value["page"]["remaining"],0)
        token = value["page"]["next"]
        for wrong in (replace(req,path="pkg/use.py",symbol="wrapper",continuation=token),
                      replace(req,continuation="1.00001."+"0"*64),replace(req,continuation=token[:-1]+"g"),
                      replace(req,continuation=f"1.{int(token.split('.')[1])+1}.{token.split('.')[2]}")):
            denied = run_operation(OPERATION,wrong)
            self.assertEqual(denied["status"],"recheck")
            self.assertNotIn("links",denied)
        previous_state = self.fixture.state
        foreign_state = self.fixture.fixture.root / "foreign-index"
        foreign_state.mkdir(mode=0o700)
        self.fixture.state = foreign_state
        try:
            foreign = self.fixture.report(self.fixture.repo.git("rev-parse","HEAD"))
        finally:
            self.fixture.state = previous_state
        foreign_request = self.fixture.request(foreign,path=req.path,symbol=req.symbol,directory=foreign_state)
        self.assertEqual(run_operation(OPERATION,replace(foreign_request,continuation=token))["status"],"recheck")
        self.fixture.repo.put("pkg/unrelated.py",b"def other():\n    return 17\n")
        newer_revision = self.fixture.repo.commit()
        newer = self.fixture.report(newer_revision)
        self.assertEqual(run_operation(OPERATION,replace(self.fixture.request(newer,path=req.path,symbol=req.symbol),continuation=token))["status"],"recheck")
        cancel = Event()
        cancel.set()
        stopped = run_operation(OPERATION,replace(req,continuation=token),cancel=cancel)
        self.assertEqual((stopped["status"],stopped["reason"]),("recheck","cancelled"))
        self.assertNotIn("links",stopped)
        collected = list(value["links"])
        while token is not None:
            previous = len(collected)
            value = self._call(report,path=req.path,symbol=req.symbol,continuation=token)
            self.assertEqual(value["freshness"],"historical_commit")
            self.assertEqual(value["page"]["offset"],previous)
            self.assertEqual(value["counts"]["lexical"]["total"],50)
            self.assertTrue(value["links"])
            collected.extend(value["links"])
            self.assertEqual(value["page"]["remaining"],50-len(collected))
            token = value["page"]["next"]
            self.assertLessEqual(len(collected),50)
        self.assertEqual(len(collected),50)
        self.assertEqual(len({dependency_metadata.canonical(r) for r in collected}),50)
        raw = json.loads(report[0].read_bytes())
        incident = [(e["source"]["id"],e["target"]["id"],e["span"]) for e in raw["edges"]
                    if any((n["path"],n["name"])==(req.path,req.symbol) for n in (e["source"],e["target"]))]
        self.assertEqual([(r["source"]["id"],r["target"]["id"],r["span"]) for r in collected],incident)
