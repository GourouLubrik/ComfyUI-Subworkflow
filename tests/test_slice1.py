"""
Automated unit tests for ComfyUI-Subworkflow Slice 1:
- Muted nodes (mode=2)
- Explicit `value` socket binding on SubworkflowOutput / SubworkflowModifier
- Nested native subgraphs, chained bypasses, and widget-value outputs
- Recursion / cycle detection (subworkflow & subgraph & link cycles)
- Dead-branch pruning while preserving OUTPUT_NODE side-effect branches
- Core ComfyUI primitive node default extraction (INT/FLOAT/STRING/BOOLEAN)
- API-format concrete slot type inference
- Hardened SubworkflowModifierSource._resolve_target (constant primitive links)
- Multi-user workflows path + path traversal guard
- Smart content-hash caching (fingerprint_inputs)
- Non-blocking async server_routes
"""
import asyncio
import importlib
import json
import math
import os
import sys
import tempfile
import types
import unittest


def _install_comfy_mocks(user_dir: str):
    class FakeGBNode:
        def __init__(self, class_type, id):
            self.class_type = class_type
            self.id = id
            self.inputs = {}
            self.override_display_id = None

        def set_input(self, k, v):
            self.inputs[k] = v

        def set_override_display_id(self, v):
            self.override_display_id = v

        def out(self, slot):
            return [self.id, slot]

    class FakeGraphBuilder:
        def __init__(self):
            self.nodes = {}

        def node(self, class_type, id):
            n = FakeGBNode(class_type, id)
            self.nodes[id] = n
            return n

        def finalize(self):
            return {nid: {"class_type": n.class_type, "inputs": dict(n.inputs)} for nid, n in self.nodes.items()}

    comfy_exec = types.ModuleType("comfy_execution")
    graph_utils = types.ModuleType("comfy_execution.graph_utils")
    graph_utils.GraphBuilder = FakeGraphBuilder
    sys.modules["comfy_execution"] = comfy_exec
    sys.modules["comfy_execution.graph_utils"] = graph_utils

    class FakeIOType:
        @classmethod
        def Input(cls, id, **kw): return ("input", cls.__name__, id, kw)
        @classmethod
        def Output(cls, **kw): return ("output", cls.__name__, kw)
        @classmethod
        def Template(cls, name): return ("template", name)

    class FakeNodeOutput:
        def __init__(self, *args, expand=None):
            self.args = args
            self.expand = expand

    class FakeSchema:
        def __init__(self, **kw):
            self.kw = kw

    class FakeComfyNode:
        pass

    io_mod = types.SimpleNamespace(
        ComfyNode=FakeComfyNode,
        Schema=FakeSchema,
        NodeOutput=FakeNodeOutput,
        MatchType=type("MatchType", (FakeIOType,), {}),
        AnyType=type("AnyType", (FakeIOType,), {}),
        String=type("String", (FakeIOType,), {}),
        Boolean=type("Boolean", (FakeIOType,), {}),
        Combo=type("Combo", (FakeIOType,), {}),
        Hidden=types.SimpleNamespace(prompt="PROMPT", unique_id="UNIQUE_ID", dynprompt="DYNPROMPT"),
    )
    comfy_api = types.ModuleType("comfy_api")
    comfy_api_latest = types.ModuleType("comfy_api.latest")
    comfy_api_latest.io = io_mod
    comfy_api_latest.ComfyExtension = object
    sys.modules["comfy_api"] = comfy_api
    sys.modules["comfy_api.latest"] = comfy_api_latest

    folder_paths = types.ModuleType("folder_paths")
    folder_paths.base_path = os.path.dirname(user_dir)
    folder_paths.get_user_directory = lambda: user_dir
    sys.modules["folder_paths"] = folder_paths

    # Node classes
    class MockStringNode:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"text": ("STRING", {"default": "default_txt"})}}

    class MockPassthroughStr:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"text": ("STRING", {"default": ""})}}

    class MockIntNode:
        RETURN_TYPES = ("INT",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"seed": ("INT", {"default": 0, "min": 0, "max": 1000, "control_after_generate": True})}}

    class MockSaveImage:
        OUTPUT_NODE = True
        RETURN_TYPES = ()
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"images": ("IMAGE",)}}

    class MockImageGen:
        RETURN_TYPES = ("IMAGE",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"text": ("STRING", {"default": ""})}}

    class MockPrimitiveString:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"value": ("STRING", {"default": ""})}}

    class MockPrimitiveInt:
        RETURN_TYPES = ("INT",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"value": ("INT", {"default": 0})}}

    class MockPrimitiveBoolean:
        RETURN_TYPES = ("BOOLEAN",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"value": ("BOOLEAN", {"default": False})}}

    class MockBoundary:
        RETURN_TYPES = ("*",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"slot_name": ("STRING", {"default": "x"})}}

    nodes_mod = types.ModuleType("nodes")
    nodes_mod.NODE_CLASS_MAPPINGS = {
        "StringNode": MockStringNode,
        "PassthroughStr": MockPassthroughStr,
        "IntNode": MockIntNode,
        "SaveImage": MockSaveImage,
        "ImageGen": MockImageGen,
        "PrimitiveString": MockPrimitiveString,
        "PrimitiveInt": MockPrimitiveInt,
        "PrimitiveBoolean": MockPrimitiveBoolean,
        "SWF_SubworkflowInput": MockBoundary,
        "SWF_SubworkflowOutput": MockBoundary,
        "SWF_SubworkflowModifier": MockBoundary,
        "SWF_SubworkflowOutputCollector": MockBoundary,
    }
    sys.modules["nodes"] = nodes_mod

    aiohttp_mod = types.ModuleType("aiohttp")
    aiohttp_mod.web = types.SimpleNamespace(Request=object, json_response=lambda x: x)
    sys.modules["aiohttp"] = aiohttp_mod


class Slice1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.user_dir = os.path.join(cls._tmp.name, "custom_user_dir")
        os.makedirs(os.path.join(cls.user_dir, "default", "workflows"), exist_ok=True)
        os.makedirs(os.path.join(cls.user_dir, "alice", "workflows"), exist_ok=True)
        mock_keys = (
            "comfy_execution",
            "comfy_execution.graph_utils",
            "comfy_api",
            "comfy_api.latest",
            "folder_paths",
            "nodes",
            "aiohttp",
            "server",
        )
        cls._saved_modules = {k: sys.modules.get(k) for k in mock_keys}
        _install_comfy_mocks(cls.user_dir)

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        parent = os.path.dirname(repo_root)
        pkg_name = os.path.basename(repo_root)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        cls.wu = importlib.reload(importlib.import_module(f"{pkg_name}.workflow_utils"))
        cls.wn = importlib.reload(importlib.import_module(f"{pkg_name}.workflow_node"))
        cls.sr = importlib.reload(importlib.import_module(f"{pkg_name}.server_routes"))

    @classmethod
    def tearDownClass(cls):
        for k, prev in cls._saved_modules.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev
        cls._tmp.cleanup()

    def test_01_muted_nodes_ignored_and_fallback_to_widget(self):
        wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "UninstalledMutedNode",
                    "mode": 2,  # MUTED
                    "outputs": [{"name": "out", "type": "STRING", "links": [10]}],
                },
                {
                    "id": 2,
                    "type": "StringNode",
                    "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": 10}],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [20]}],
                    "widgets_values": ["kept_widget_value"],
                },
                {
                    "id": 3,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 20}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["out"],
                },
            ],
            "links": [
                [10, 1, 0, 2, 0, "STRING"],
                [20, 2, 0, 3, 0, "STRING"],
            ],
        }
        # Validation ignores muted uninstalled node
        self.wu.validate_workflow_nodes_installed(wf)
        out_refs, g = self.wu.build_expansion(wf, {})
        self.assertNotIn("1", g.nodes)
        self.assertIn("2", g.nodes)
        self.assertEqual(g.nodes["2"].inputs["text"], "kept_widget_value")
        self.assertEqual(len(out_refs), 1)

    def test_02_dst_to_src_binds_explicit_value_socket_not_slot_name(self):
        wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "StringNode",
                    "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": None}],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [1]}],
                    "widgets_values": ["wrong_slot_name_link"],
                },
                {
                    "id": 2,
                    "type": "StringNode",
                    "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": None}],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [2]}],
                    "widgets_values": ["right_value_link"],
                },
                {
                    "id": 3,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [
                        {"name": "slot_name", "type": "STRING", "widget": {"name": "slot_name"}, "link": 1},
                        {"name": "value", "type": "STRING", "link": 2},
                    ],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["out"],
                },
            ],
            # Put slot_name link FIRST so naive dst_to_src.setdefault() would fail!
            "links": [
                [1, 1, 0, 3, 0, "STRING"],
                [2, 2, 0, 3, 1, "STRING"],
            ],
        }
        out_refs, g = self.wu.build_expansion(wf, {})
        collector_id = out_refs[0][0]
        self.assertEqual(g.nodes[collector_id].inputs["value"], ["2", 0])
        # Node 1 only fed slot_name and should be pruned as a dead branch!
        self.assertNotIn("1", g.nodes)
        self.assertIn("2", g.nodes)

    def test_03_nested_subgraphs_and_chained_bypasses(self):
        inner_sg_id = "11111111-1111-1111-1111-111111111111"
        outer_sg_id = "22222222-2222-2222-2222-222222222222"
        wf = {
            "definitions": {
                "subgraphs": [
                    {
                        "id": inner_sg_id,
                        "inputNode": {"id": -10},
                        "inputs": [{"name": "in_s", "type": "STRING"}],
                        "outputs": [{"name": "out_s", "type": "STRING", "linkIds": [103]}],
                        "nodes": [
                            {
                                "id": 1,
                                "type": "PassthroughStr",
                                "mode": 4,  # BYPASS #1
                                "inputs": [{"name": "text", "type": "STRING", "link": 101}],
                                "outputs": [{"name": "STRING", "type": "STRING", "links": [102]}],
                            },
                            {
                                "id": 2,
                                "type": "PassthroughStr",
                                "mode": 4,  # BYPASS #2 (chained!)
                                "inputs": [{"name": "text", "type": "STRING", "link": 102}],
                                "outputs": [{"name": "STRING", "type": "STRING", "links": [103]}],
                            },
                        ],
                        "links": [
                            [101, -10, 0, 1, 0, "STRING"],
                            [102, 1, 0, 2, 0, "STRING"],
                            [103, 2, 0, -20, 0, "STRING"],
                        ],
                    },
                    {
                        "id": outer_sg_id,
                        "inputNode": {"id": -10},
                        "inputs": [{"name": "x", "type": "STRING"}],
                        "outputs": [{"name": "y", "type": "STRING", "linkIds": [202]}],
                        "nodes": [
                            {
                                "id": 5,
                                "type": inner_sg_id,
                                "inputs": [{"name": "in_s", "type": "STRING", "link": 201}],
                                "outputs": [{"name": "out_s", "type": "STRING", "links": [202]}],
                            }
                        ],
                        "links": [
                            [201, -10, 0, 5, 0, "STRING"],
                            [202, 5, 0, -20, 0, "STRING"],
                        ],
                    },
                ]
            },
            "nodes": [
                {
                    "id": 10,
                    "type": "StringNode",
                    "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": None}],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [301]}],
                    "widgets_values": ["nested_ok"],
                },
                {
                    "id": 20,
                    "type": outer_sg_id,
                    "inputs": [{"name": "x", "type": "STRING", "link": 301}],
                    "outputs": [{"name": "y", "type": "STRING", "links": [302]}],
                },
                {
                    "id": 30,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 302}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["result"],
                },
            ],
            "links": [
                [301, 10, 0, 20, 0, "STRING"],
                [302, 20, 0, 30, 0, "STRING"],
            ],
        }
        out_refs, g = self.wu.build_expansion(wf, {})
        collector_id = out_refs[0][0]
        # Chained bypasses inside nested subgraph resolve cleanly all the way back to node 10!
        self.assertEqual(g.nodes[collector_id].inputs["value"], ["10", 0])

    def test_04_dead_branch_pruning_preserves_output_nodes(self):
        wf = {
            "1": {"class_type": "StringNode", "inputs": {"text": "used_for_out"}},
            "2": {"class_type": "StringNode", "inputs": {"text": "dead_disconnected"}},
            "3": {"class_type": "ImageGen", "inputs": {"text": "for_save"}},
            "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0]}},
            "10": {"class_type": "SWF_SubworkflowOutput", "inputs": {"slot_name": "out", "value": ["1", 0]}},
        }
        out_refs, g = self.wu.build_expansion(wf, {})
        self.assertIn("1", g.nodes)       # feeds SubworkflowOutput
        self.assertNotIn("2", g.nodes)    # dead branch pruned!
        self.assertIn("3", g.nodes)       # feeds SaveImage (OUTPUT_NODE)
        self.assertIn("4", g.nodes)       # SaveImage (OUTPUT_NODE) preserved!

    def test_05_core_primitive_node_default_extraction(self):
        wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "PrimitiveString",
                    "inputs": [],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [10]}],
                    "widgets_values": ["hello_default"],
                },
                {
                    "id": 2,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 10}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["prompt"],
                },
                {
                    "id": 3,
                    "type": "PrimitiveInt",
                    "inputs": [],
                    "outputs": [{"name": "INT", "type": "INT", "links": [11]}],
                    "widgets_values": [77],
                },
                {
                    "id": 4,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "INT", "link": 11}],
                    "outputs": [{"name": "value", "type": "INT", "links": []}],
                    "widgets_values": ["steps"],
                },
                {
                    "id": 5,
                    "type": "PrimitiveBoolean",
                    "inputs": [],
                    "outputs": [{"name": "BOOLEAN", "type": "BOOLEAN", "links": [12]}],
                    "widgets_values": [True],
                },
                {
                    "id": 6,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "BOOLEAN", "link": 12}],
                    "outputs": [{"name": "value", "type": "BOOLEAN", "links": []}],
                    "widgets_values": ["enabled"],
                },
            ],
            "links": [
                [10, 1, 0, 2, 0, "STRING"],
                [11, 3, 0, 4, 0, "INT"],
                [12, 5, 0, 6, 0, "BOOLEAN"],
            ],
        }
        info = self.wu.get_workflow_interface(wf)
        by_name = {i["slot_name"]: i for i in info["inputs"]}
        self.assertEqual(by_name["prompt"]["default"], "hello_default")
        self.assertEqual(by_name["steps"]["default"], 77)
        self.assertIs(by_name["enabled"]["default"], True)

    def test_06_api_format_concrete_type_inference(self):
        api_wf = {
            "1": {"class_type": "SWF_SubworkflowInput", "inputs": {"slot_name": "prompt", "value": "hi"}},
            "2": {"class_type": "ImageGen", "inputs": {"text": ["1", 0]}},
            "3": {"class_type": "SWF_SubworkflowOutput", "inputs": {"slot_name": "img", "value": ["2", 0]}},
        }
        info = self.wu.get_workflow_interface(api_wf)
        self.assertEqual(info["inputs"][0]["type"], "STRING")
        self.assertEqual(info["outputs"][0]["type"], "IMAGE")

    def test_07_multi_user_dir_and_path_traversal_blocked(self):
        # Write a workflow in custom_user_dir/default/workflows and custom_user_dir/alice/workflows
        default_wf = os.path.join(self.user_dir, "default", "workflows", "ok.json")
        alice_wf = os.path.join(self.user_dir, "alice", "workflows", "alice_only.json")
        secret_file = os.path.join(self.user_dir, "secret.json")
        with open(default_wf, "w", encoding="utf-8") as f:
            json.dump({"nodes": [], "links": []}, f)
        with open(alice_wf, "w", encoding="utf-8") as f:
            json.dump({"nodes": [], "links": []}, f)
        with open(secret_file, "w", encoding="utf-8") as f:
            json.dump({"secret": True}, f)

        self.assertIn("ok.json", self.wu.list_workflow_files())
        self.assertIn("alice_only.json", self.wu.list_workflow_files(user_id="alice"))
        self.assertNotIn("alice_only.json", self.wu.list_workflow_files())

        with self.assertRaises(ValueError):
            self.wu.load_workflow_file("../../secret.json")
        with self.assertRaises(ValueError):
            self.wu.load_workflow_file("/etc/passwd")
        with self.assertRaises(ValueError):
            self.wu.list_workflow_files(user_id="../escape")

    def test_08_smart_caching_fingerprint_inputs(self):
        wf_path = os.path.join(self.user_dir, "default", "workflows", "cache_test.json")
        static_wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "IntNode",
                    "inputs": [{"name": "seed", "type": "INT", "widget": {"name": "seed"}, "link": None}],
                    "outputs": [],
                    "widgets_values": [123, "fixed"],
                }
            ],
            "links": [],
        }
        with open(wf_path, "w", encoding="utf-8") as f:
            json.dump(static_wf, f)

        fp1 = self.wn.Subworkflow.fingerprint_inputs(workflow="cache_test.json", reload_each_execution=True)
        fp2 = self.wn.Subworkflow.fingerprint_inputs(workflow="cache_test.json", reload_each_execution=True)
        self.assertIsInstance(fp1, str)
        self.assertEqual(fp1, fp2)

        # Modifying the file changes the fingerprint immediately
        static_wf["nodes"][0]["widgets_values"][0] = 456
        with open(wf_path, "w", encoding="utf-8") as f:
            json.dump(static_wf, f)
        fp3 = self.wn.Subworkflow.fingerprint_inputs(workflow="cache_test.json", reload_each_execution=True)
        self.assertNotEqual(fp1, fp3)

        # Keep-loaded workflow with active `randomize` returns NaN so seed advances
        rand_wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "IntNode",
                    "inputs": [{"name": "seed", "type": "INT", "widget": {"name": "seed"}, "link": None}],
                    "outputs": [],
                    "widgets_values": [123, "randomize"],
                }
            ],
            "links": [],
        }
        self.wn.Subworkflow._loaded_workflows["file:rand.json"] = rand_wf
        with open(os.path.join(self.user_dir, "default", "workflows", "rand.json"), "w", encoding="utf-8") as f:
            json.dump(rand_wf, f)
        fp_rand = self.wn.Subworkflow.fingerprint_inputs(workflow="rand.json", reload_each_execution=False)
        self.assertTrue(math.isnan(fp_rand))

    def test_09_subworkflow_recursion_detection(self):
        class FakeDynPrompt:
            pass
        dp = FakeDynPrompt()
        self.wn.Subworkflow._check_and_record_recursion(dp, "10", "file:a.json")
        self.wn.Subworkflow._check_and_record_recursion(dp, "10:20", "file:b.json")
        with self.assertRaises(ValueError) as ctx:
            self.wn.Subworkflow._check_and_record_recursion(dp, "10:20:30", "file:a.json")
        self.assertIn("Recursive subworkflow cycle detected", str(ctx.exception))

    def test_10_modifier_source_resolves_constant_primitive_link(self):
        class FakeDynPrompt:
            def __init__(self, nodes):
                self._nodes = nodes
            def has_node(self, nid):
                return str(nid) in self._nodes
            def get_node(self, nid):
                return self._nodes[str(nid)]

        dp = FakeDynPrompt({
            "5": {"class_type": "PrimitiveString", "inputs": {"value": "ok.json"}},
            "6": {"class_type": "PrimitiveBoolean", "inputs": {"value": False}},
            "10": {
                "class_type": "SWF_Subworkflow",
                "inputs": {"workflow": ["5", 0], "reload_each_execution": ["6", 0]},
            },
        })
        tid, src_cls, src_kwargs, reload_flag = self.wn.SubworkflowModifierSource._resolve_target(
            "10 | ok.json", dynprompt=dp
        )
        self.assertEqual(tid, "10")
        self.assertIs(src_cls, self.wn.Subworkflow)
        self.assertEqual(src_kwargs, {"workflow": "ok.json"})
        self.assertIs(reload_flag, False)

    def test_11_async_server_routes_multi_user(self):
        registered = {}

        class FakeRoutes:
            def get(self, path):
                def dec(fn):
                    registered[path] = fn
                    return fn
                return dec

        class FakeUserManager:
            def get_request_user_id(self, req):
                return req.user_id

        fake_server = types.SimpleNamespace(
            routes=FakeRoutes(),
            user_manager=FakeUserManager(),
        )
        server_mod = types.ModuleType("server")
        server_mod.PromptServer = types.SimpleNamespace(instance=fake_server)
        sys.modules["server"] = server_mod

        self.sr.setup_routes()
        self.assertIn("/subworkflow/list", registered)
        self.assertIn("/subworkflow/info", registered)

        req_alice = types.SimpleNamespace(
            user_id="alice",
            rel_url=types.SimpleNamespace(query={"source": "file", "workflow": "alice_only.json"}),
        )
        lst = asyncio.run(registered["/subworkflow/list"](req_alice))
        self.assertIn("alice_only.json", lst)
        info = asyncio.run(registered["/subworkflow/info"](req_alice))
        self.assertIsNone(info["error"])

        req_traversal = types.SimpleNamespace(
            user_id="default",
            rel_url=types.SimpleNamespace(query={"source": "file", "workflow": "../../secret.json"}),
        )
        bad = asyncio.run(registered["/subworkflow/info"](req_traversal))
        self.assertIsNotNone(bad["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
