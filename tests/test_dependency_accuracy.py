"""Stage 3d pinned lexical facts: expected calls and bounded unknowns."""

import ast
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_dependency_links as fixture

from project_controller import dependency_graph
from project_controller import dependency_metadata as metadata
from project_controller.dependency_links import OPERATION, run_operation

CONTROL = b"""from pkg.core import target
def caller(flag, ctx, items):
    try:
        target()
    except Exception:
        target()
    else:
        target()
    finally:
        target()
    if flag:
        target()
    else:
        target()
    with ctx:
        target()
    for item in items:
        target()
    while flag:
        target()
        break
    return target()
class C:
    def method(self):
        return target()
def outer():
    def inner():
        return target()
    return inner()
"""
EXPECTED_CONTROL = (
    ("caller",4,8), ("caller",6,8), ("caller",8,8), ("caller",10,8),
    ("caller",12,8), ("caller",14,8), ("caller",16,8), ("caller",18,8),
    ("caller",20,8), ("caller",22,11), ("C.method",25,15), ("outer.<locals>.inner",28,15),
)


def facts(source, path="pkg/use.py"):
    result = metadata.parse_file(path, "1"*40, source)
    assert result["status"] == "parsed", result
    assert metadata.valid_file(result), result
    return result


def imported(row):
    return {(r[0],r[3][0],r[3][1]) for r in row["calls"] if r[1:3] == ["pkg.core","target"]}


def ast_columns(source, name):
    return {(node.lineno,node.col_offset) for node in ast.walk(ast.parse(source))
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id==name}


class LexicalAccuracyTests(unittest.TestCase):
    def test_control_flow_methods_and_nested_function_exact_occurrences(self):
        row = facts(CONTROL)
        self.assertEqual(imported(row), {(source,line,line) for source,line,_ in EXPECTED_CONTROL})
        self.assertEqual(ast_columns(CONTROL,"target"), {(line,col) for _,line,col in EXPECTED_CONTROL})
        self.assertIn(["outer","pkg.use","outer.<locals>.inner",[29,29]], row["calls"])
        self.assertIn((29,11), ast_columns(CONTROL,"inner"))
        # This is static lexical evidence, not proof either branch executes.
        target = facts(b"def target():\n    return 1\n","pkg/core.py")
        for file in (target,row):
            file["unique_module"] = True
        graph = dependency_graph.resolve([target,row])
        self.assertEqual({(e["source"]["name"],e["span"][0],e["target"]["name"])
                          for e in graph.edges if e["kind"]=="call"}, {
            *((name,line,"target") for name,line,_ in EXPECTED_CONTROL),
            ("outer",29,"outer.<locals>.inner"),
        })

    def test_qualified_incoming_target_is_valid_only_inside_same_file(self):
        row = facts(CONTROL)
        row["unique_module"] = True
        graph = dependency_graph.resolve([row])
        internal = next(e for e in graph.edges if e["target"]["name"] == "outer.<locals>.inner")
        self.assertTrue(dependency_graph._valid_edge(internal,metadata.COMPACT_PROFILE,candidate=False))
        other = facts(b"def outer():\n    def inner():\n        return 1\n","pkg/foreign.py")
        other["unique_module"] = True
        forged = dict(internal,target=dependency_graph._node(other,"outer.<locals>.inner",[2,3]))
        self.assertFalse(dependency_graph._valid_edge(forged,metadata.COMPACT_PROFILE,candidate=False))

    def test_proven_unreachable_paths_and_short_circuit_never_become_call_facts(self):
        source = b"""from pkg.core import target
def returned():
    return 1
    target()
def ternary():
    return target() if False else 0
def short():
    return False and target()
def other_short():
    return True or target()
def branch():
    if False:
        target()
    else:
        target()
def loop():
    while False:
        target()
    for item in ():
        target()
    for item in (1,):
        break
        target()
    while True:
        continue
        target()
    target()
def raises():
    raise RuntimeError()
    target()
def try_return():
    try:
        return 1
    except Exception:
        return 2
    else:
        target()
    finally:
        target()
    target()
def asserted():
    assert True, target()
    return target()
"""
        row = facts(source)
        expected = {("branch",15,15),("try_return",39,39),("asserted",43,43)}
        self.assertEqual(imported(row), expected)
        self.assertTrue({(line,col) for line,col in ast_columns(source,"target") if line in {15,39,43}}
                        == {(15,8),(39,8),(43,11)})
        self.assertIn("lexical_call_unresolved",row["issues"])

    def test_literal_container_conditions_and_nonempty_loop_abrupt_exit(self):
        source = b"""from pkg.core import target
def empty():
    if []:
        target()
    if {}:
        target()
    if ():
        target()
    while []:
        target()
    return target()
def nonempty():
    if [1]:
        return 0
    else:
        target()
    target()
def returning():
    for i in (1,):
        return 0
    else:
        target()
    target()
def breaking():
    for i in [1]:
        break
    else:
        target()
    target()
def continuing():
    for i in {1}:
        continue
    else:
        target()
    target()
def maybe(items):
    for i in [*items]:
        return 0
    else:
        target()
    target()
def maybe_dict(items):
    if {**items}:
        target()
    else:
        target()
"""
        row = facts(source)
        expected = {("empty",11,11),("breaking",29,29),("continuing",34,34),
                    ("continuing",35,35),("maybe",40,40),("maybe",41,41),
                    ("maybe_dict",44,44),("maybe_dict",46,46)}
        self.assertEqual(imported(row), expected)
        self.assertEqual({(line,col) for line,col in ast_columns(source,"target")
                          if line in {r[1] for r in expected}},
                         {(11,11),(29,4),(34,8),(35,4),(40,8),(41,4),(44,8),(46,8)})
        self.assertIn("lexical_call_unresolved",row["issues"])

    def test_decorated_nested_destination_uncertain_but_body_still_observed(self):
        source = b"""from pkg.core import target
def replacement():
    return 1
def deco(fn):
    return replacement
def outer():
    @deco
    def inner():
        return target()
    return inner()
"""
        row = facts(source)
        self.assertEqual(imported(row), {("outer.<locals>.inner",9,9)})
        self.assertTrue(next(f[3] for f in row["functions"] if f[0]=="outer.<locals>.inner"))
        self.assertNotIn(["outer","pkg.use","outer.<locals>.inner",[10,10]], row["calls"])
        self.assertIn("ambiguous_function_binding", row["issues"])
        row["unique_module"] = True
        core = facts(b"def target():\n    return 1\n", "pkg/core.py")
        core["unique_module"] = True
        graph = dependency_graph.resolve([row,core])
        self.assertEqual({(e["source"]["name"],e["target"]["name"],tuple(e["span"]))
                          for e in graph.edges if e["kind"]=="call"},
                         {("outer.<locals>.inner","target",(9,9))})

    def test_literal_boolean_conditions_and_nonthrowing_try_prune_dead_suites(self):
        source = b"""from pkg.core import target
def branch(flag):
    if True or flag:
        target()
        return 1
    target()
def loop(flag):
    while False and flag:
        target()
    else:
        target()
def guarded():
    try:
        pass
    except Exception:
        target()
    else:
        target()
    finally:
        target()
def returns():
    try:
        return 1
    except Exception:
        target()
    finally:
        target()
    target()
"""
        row = facts(source)
        self.assertEqual(imported(row), {
            ("branch",4,4),("loop",11,11),("guarded",18,18),("guarded",20,20),("returns",27,27)
        })
        self.assertIn("lexical_call_unresolved",row["issues"])

    def test_unrelated_shadow_does_not_hide_unambiguous_name_but_local_rebind_does(self):
        source = b"""from pkg.core import target
def shadow(target):
    return target()
def good():
    return target()
def rebound():
    target()
    target = None
def conditional(flag):
    if flag:
        from pkg.core import target
    return target()
def outer(target):
    def inner():
        return target()
    return inner()
class C:
    target = None
    def method(self):
        return target()
def local():
    from pkg.core import target as direct
    return direct()
def closure():
    from pkg.core import target as captured
    def child():
        return captured()
    return child()
"""
        row = facts(source)
        self.assertEqual(imported(row), {
            ("good",5,5),("C.method",20,20),("local",23,23),("closure.<locals>.child",27,27)
        })
        self.assertIn("conditional_import",row["issues"])
        self.assertIn("lexical_call_unresolved",row["issues"])

    def test_direct_and_indirect_module_member_mutation_remain_unknown(self):
        for mutation in (b"core.target = None\n", b"other = core\nother.target = None\n",
                         b"other = core\nlast = other\ndel last.target\n"):
            with self.subTest(mutation=mutation):
                row = facts(b"import pkg.core as core\nfrom pkg.core import target\n"+mutation+
                            b"def caller():\n    return core.target()\ndef direct():\n    return target()\n")
                self.assertEqual(row["calls"],[])
                self.assertIn("lexical_call_unresolved",row["issues"])
        row = facts(b"import pkg.core as core\ndef known():\n    return core.target()\n"
                    b"def arbitrary(obj):\n    return obj.target()\n")
        self.assertEqual(imported(row), {("known",3,3)})
        self.assertIn("lexical_call_unresolved",row["issues"])

    def test_unreachable_definition_cannot_be_a_confirmed_destination(self):
        target = facts(b"raise RuntimeError()\ndef target():\n    return 1\n","pkg/core.py")
        caller = facts(b"from pkg.core import target\ndef caller():\n    return target()\n")
        for file in (target,caller):
            file["unique_module"] = True
        self.assertTrue(target["functions"][0][3])
        graph = dependency_graph.resolve([target,caller])
        self.assertFalse(any(e["kind"]=="call" and e["target"]["name"]=="target" for e in graph.edges))
        self.assertIn("call_target_unresolved",graph.issues["pkg/use.py"])

    def test_taint_package_member_paths_and_simple_unpacked_aliases_without_confirming_objects(self):
        for source in (
            b"import pkg.core as core\n(other,) = (core,)\nother.target = None\ndef caller():\n    return core.target()\n",
            b"import pkg.core\npkg.core.target = None\nfrom pkg.core import target\ndef caller():\n    return target()\n",
            b"from pkg import core as other\nother.target = None\nimport pkg.core as core\ndef caller():\n    return core.target()\n",
        ):
            with self.subTest(source=source):
                row=facts(source)
                self.assertEqual(imported(row),set())
                self.assertIn("lexical_call_unresolved",row["issues"])

    def test_qualified_module_aliases_only_taint_member_calls(self):
        for source in (
            b"import pkg.core\nimport pkg.core as core\nother = pkg.core\nother.target = None\ndef caller():\n    return core.target()\n",
            b"import pkg as package\nimport pkg.core as core\nother = package.core\nother.target = None\ndef caller():\n    return core.target()\n",
            b"import pkg.core\nfrom pkg.core import target\nother = pkg.core\nother.target = None\ndef caller():\n    return target()\n",
            b"import pkg\nimport pkg.core as core\np = pkg.core\nother = p\nother.target = None\ndef caller():\n    return core.target()\n",
            b"import pkg\nimport pkg.sub.core as core\np = pkg.sub\nother = p.core\nother.target = None\ndef caller():\n    return core.target()\n",
        ):
            with self.subTest(source=source):
                row = facts(source)
                self.assertEqual(row["calls"], [])
                self.assertIn("lexical_call_unresolved", row["issues"])
        stable = facts(b"import pkg.core\nimport pkg.core as core\nother = pkg.core\n"
                       b"def caller():\n    return core.target()\ndef uncertain():\n    return other.target()\n")
        self.assertEqual(imported(stable), {("caller",5,5)})

    def test_dynamic_namespace_unknown_but_explicit_read_only_view_keeps_lexical_call(self):
        for dynamic in (b"vars(obj)['target'] = None\n", b"vars()['target'] = None\n",
                        b"exec('target = None')\n", b"from pkg.core import *\n",
                        b"import importlib\nimportlib.import_module('pkg.core')\n"):
            with self.subTest(dynamic=dynamic):
                row = facts(b"from pkg.core import target\n"+dynamic+b"def caller():\n    return target()\n")
                self.assertEqual(row["calls"],[])
        source = b"from pkg.core import target\ndef caller(args):\n    if any(len(v)!=1 for v in vars(args).values()):\n        return 0\n    return target()\n"
        row = facts(source)
        self.assertEqual(imported(row), {("caller",5,5)})
        self.assertIn("lexical_call_unresolved",row["issues"])
        rebound = facts(source.replace(b"caller(args)",b"caller(args, vars)"))
        self.assertEqual(rebound["calls"],[])


@unittest.skipUnless(fixture.git_fixture.GIT, "Git is required for public lexical evidence")
class PublicAccuracyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.DependencyLinksTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    @staticmethod
    def _incident_rows(graph, path, symbol):
        def pointer(node):
            return {"id": node["id"], "path": node["path"],
                    "symbol": node["name"], "span": node["span"]}

        rows = []
        for edge in graph["edges"]:
            source, target = edge["source"], edge["target"]
            outgoing = (source["path"], source["name"]) == (path, symbol)
            incoming = (target["path"], target["name"]) == (path, symbol)
            if edge["kind"] == "call" and (outgoing or incoming):
                direction = "self" if outgoing and incoming else "outgoing" if outgoing else "incoming"
                rows.append({"category": "lexical", "direction": direction, "kind": "call",
                             "source": pointer(source), "target": pointer(target), "span": edge["span"],
                             "evidence": edge["evidence"], "test_reference": False})
        return rows

    def _public_endpoint(self, report, graph, path, symbol):
        req = self.fixture.request(report,path=path,symbol=symbol)
        value = run_operation(OPERATION,req)
        self.assertEqual(value,self.fixture.call(report,path=path,symbol=symbol,code=4))
        self.assertEqual(value["runtime"],"not_observed")
        expected = self._incident_rows(graph,path,symbol)
        shown = value["counts"]["lexical"]["shown"]
        self.assertEqual(value["counts"]["lexical"]["total"],len(expected))
        self.assertEqual(value["links"],expected[:shown])
        self.assertEqual(len(value["links"]),shown)
        self.assertEqual(value["omitted_rows"],len(expected)-shown)
        self.assertEqual(value["connection_status"],"recorded_in_scope")
        # These fixtures contain only call rows and fewer than the row cap.
        # IDs include analyzer version and source bytes, so their canonical
        # order (and the number that fit) can vary. Prove the next row really
        # cannot fit, rather than expecting an arbitrary five to be shown.
        self.assertLess(len(expected),12)
        if value["omitted_rows"]:
            next_value = dict(value,links=expected[:shown+1],omitted_rows=value["omitted_rows"]-1,
                              counts=dict(value["counts"],lexical={"total":len(expected),"shown":shown+1}))
            self.assertGreater(len(metadata.canonical(next_value))+1,4096)
            self.assertEqual(value["status"],"incomplete")
        return value,expected

    @staticmethod
    def _coordinates(rows):
        return {(r["direction"],r["source"]["symbol"],r["target"]["symbol"],tuple(r["span"])) for r in rows}

    def _check_actual_operation(self,path):
        source = (Path(__file__).resolve().parents[1] / "project_controller/dependency_links.py").read_bytes()
        body = ast.parse(source)
        incoming = [(n.lineno,n.col_offset) for n in ast.walk(body) if isinstance(n,ast.Call)
                    and isinstance(n.func,ast.Name) and n.func.id=="run_operation"]
        self.assertEqual(len(incoming),1)
        self.fixture.repo.put(path,source)
        revision = self.fixture.repo.commit()
        report = self.fixture.report(revision,"--profile","broad","--focus",path)
        raw = report[0].read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),report[1])
        graph = json.loads(raw)
        self.assertEqual((graph["tree"],graph["commit"]),(report[2],revision))
        value,incident = self._public_endpoint(report,graph,path,"run_operation")
        definition = next(n for n in body.body if isinstance(n,ast.FunctionDef) and n.name=="run_operation")
        self.assertEqual(value["definition"]["span"], [definition.lineno,definition.end_lineno])
        self.assertEqual(incoming[0][1],17)
        expected = {("incoming","dependency_links_command","run_operation",(incoming[0][0],incoming[0][0]))}
        counterparts = {"dependency_links_command": ("outgoing","dependency_links_command","run_operation",(incoming[0][0],incoming[0][0]))}
        for name,column in (("_valid_request",11),("_observe",15)):
            node = next(child for child in ast.walk(definition) if isinstance(child,ast.Call)
                        and isinstance(child.func,ast.Name) and child.func.id==name)
            self.assertEqual(node.col_offset,column)
            expected.add(("outgoing","run_operation",name,(node.lineno,node.lineno)))
            counterparts[name] = ("incoming","run_operation",name,(node.lineno,node.lineno))
        base_calls = [child for child in ast.walk(definition) if isinstance(child,ast.Call)
                      and isinstance(child.func,ast.Name) and child.func.id=="_base"]
        self.assertEqual(len(base_calls),3)
        expected.update(("outgoing","run_operation","_base",(node.lineno,node.lineno)) for node in base_calls)
        self.assertEqual(self._coordinates(incident),expected)
        self.assertEqual(len(incident),6)
        self.assertGreater(value["omitted_rows"],0)
        # Inspect the other endpoint of each requested relationship. Even if
        # a runtime's canonical order hides one in both bounded replies, the
        # independently verified raw map above and exact prefix/overflow
        # checks prove it was recorded and not silently lost.
        for symbol,coordinate in counterparts.items():
            endpoint,rows = self._public_endpoint(report,graph,path,symbol)
            self.assertIn(coordinate,self._coordinates(rows))
            if not endpoint["omitted_rows"]:
                self.assertIn(coordinate,self._coordinates(endpoint["links"]))
        return value

    def test_actual_run_operation_source_and_public_pinned_report(self):
        self._check_actual_operation("project_controller/dependency_links.py")

    def test_public_run_operation_bounded_on_long_safe_relative_path(self):
        path = "project_controller/bounded_response_fixture_" + "x"*32 + "/dependency_links.py"
        value = self._check_actual_operation(path)
        self.assertGreater(value["omitted_rows"],1)



class HistoricalProfileTests(unittest.TestCase):
    def setUp(self):
        import test_dependency_reuse as reuse
        self.fixture = reuse.ReuseTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_explicit_historical_v2_read_and_no_old_checkpoint_reuse(self):
        from project_controller.dependency_checkpoint import AnalysisReuse
        from project_controller.dependency_join import build_graph
        from project_controller.dependency_snapshot import open_graph
        repo, state = self.fixture.paths
        pin = self.fixture.commit(self.fixture.t.ordinary(2))
        for mode, version in (("compact", 5), ("broad", 5), ("large", 6)):
            with self.subTest(mode=mode):
                current = metadata.PROFILES[mode]
                old = metadata.profile_for_analyzer(current.analyzer.replace("lexical-v7-", f"lexical-v{version}-"))
                self.assertIsNotNone(old)
                # Synthetic old-format fixture of simple unchanged functions.
                # Independently measured actual old artifacts are read separately.
                with patch.dict(metadata.PROFILES,{mode:old}):
                    checkpoint = list(self.fixture.scan(pin,profile=mode))[-1].checkpoint
                    graph = build_graph(repo,state,pin,checkpoint=checkpoint.digest,profile=mode,byte_budget=1<<22)
                    expected = list(open_graph(repo,state,graph).pages())
                with self.assertRaises(ValueError):
                    open_graph(repo,state,graph)
                with self.assertRaises(ValueError):
                    metadata.parse_file("pkg/use.py","1"*40,b"def sample(): pass\n",profile=old)
                before = {p.name:p.read_bytes() for p in Path(state).iterdir() if p.is_file()}
                observed = open_graph(repo,state,graph,historical=True)
                self.assertEqual(observed.analyzer,old.analyzer)
                self.assertEqual(list(observed.pages()),expected)
                self.assertEqual({p.name:p.read_bytes() for p in Path(state).iterdir() if p.is_file()},before)
                stopped = list(self.fixture.scan(pin,previous=checkpoint,profile=mode))[-1]
                self.assertEqual((stopped.status,stopped.reason),("stopped","unconfirmed_input"))
                from project_controller import dependency_map
                with patch.object(dependency_map,"parse_file",wraps=dependency_map.parse_file) as parse:
                    done=list(self.fixture.scan(pin,reuse=AnalysisReuse(pin,checkpoint),profile=mode))[-1]
                self.assertEqual([call.args[0] for call in parse.call_args_list],["f000.py","f001.py"])
                self.assertTrue(done.reuse_warning)
                self.assertTrue(done.checkpoint.complete)
                self.assertNotEqual(done.checkpoint.digest,checkpoint.digest)
                self.assertEqual(metadata.PROFILES[mode],current)
