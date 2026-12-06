"""
Automated unit tests for ComfyUI-Subworkflow Slice 2 & 3 backend contracts:
- Deterministic slot ordering (`order` widget on UI & API boundary nodes)
- Boundary nodes (`SubworkflowInput`, `SubworkflowOutput`, `SubworkflowModifier`)
  inside native subgraphs and nested native subgraphs (discovery + expansion + modifier source)
- Per-slot `is_output_list` UI metadata (V1 OUTPUT_IS_LIST, V3 GET_SCHEMA,
  LiteGraph GRID_SHAPE=6, bypass/subgraph propagation, ignoring SWF_Subworkflow wrappers)
- Inline outer widget metadata extraction (`options`, `multiline`, `min`/`max`/`step`, defaults)
  and `_apply_primitive_overrides()` coercion for INT, FLOAT, STRING, BOOLEAN, COMBO
"""
import importlib
import os
import sys
import tempfile
import types
import unittest


def _make_comfy_mocks(user_dir: str):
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
        Int=type("Int", (FakeIOType,), {}),
        String=type("String", (FakeIOType,), {}),
        Boolean=type("Boolean", (FakeIOType,), {}),
        Combo=type("Combo", (FakeIOType,), {}),
        Hidden=types.SimpleNamespace(prompt="PROMPT", unique_id="UNIQUE_ID", dynprompt="DYNPROMPT"),
    )

    class MockSamplerNode:
        RETURN_TYPES = ("LATENT",)
        OUTPUT_IS_LIST = (False,)
        @classmethod
        def INPUT_TYPES(cls):
            return {
                "required": {
                    "prompt": ("STRING", {"multiline": True, "default": "a cat"}),
                    "steps": ("INT", {"default": 20, "min": 1, "max": 100, "step": 1}),
                    "cfg": ("FLOAT", {"default": 7.5, "min": 0.0, "max": 30.0, "step": 0.5}),
                    "sampler_name": (["euler", "dpmpp_2m", "uni_pc"], {"default": "euler"}),
                    "enabled": ("BOOLEAN", {"default": True}),
                }
            }

    class MockV1ListNode:
        RETURN_TYPES = ("STRING", "INT")
        OUTPUT_IS_LIST = (True, False)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"text": ("STRING", {"default": ""})}}

    class MockV3ListOutput:
        def __init__(self, io_type, is_output_list):
            self.io_type = io_type
            self.is_output_list = is_output_list

    class MockV3ListNode:
        @classmethod
        def GET_SCHEMA(cls):
            return types.SimpleNamespace(
                outputs=[
                    MockV3ListOutput("IMAGE", True),
                    MockV3ListOutput("STRING", False),
                ]
            )
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"text": ("STRING", {"default": ""})}}

    class MockV3ComboNode:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {
                "required": {
                    "mode": ("COMBO", {"options": ["fast", "balanced", "quality"], "default": "balanced"}),
                }
            }

    class MockNestedSubworkflow:
        # Simulate SWF_Subworkflow's unbounded _OUTPUT_IS_LIST
        class _UnboundedTrue:
            def __getitem__(self, idx): return True
            def __len__(self): return 0
            def __iter__(self):
                while True:
                    yield True
        OUTPUT_IS_LIST = _UnboundedTrue()
        RETURN_TYPES = ("*",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"workflow": (["inner.json"],)}}

    class MockPrimitiveStringMultiline:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"value": ("STRING", {"multiline": True, "default": ""})}}

    class MockPassthrough:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"text": ("STRING", {"default": ""})}}

    class MockBoundary:
        RETURN_TYPES = ("*",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"slot_name": ("STRING", {"default": "x"})}}

    mods = {}
    comfy_exec = types.ModuleType("comfy_execution")
    graph_utils = types.ModuleType("comfy_execution.graph_utils")
    graph_utils.GraphBuilder = FakeGraphBuilder
    mods["comfy_execution"] = comfy_exec
    mods["comfy_execution.graph_utils"] = graph_utils

    comfy_api = types.ModuleType("comfy_api")
    comfy_api_latest = types.ModuleType("comfy_api.latest")
    comfy_api_latest.io = io_mod
    comfy_api_latest.ComfyExtension = object
    mods["comfy_api"] = comfy_api
    mods["comfy_api.latest"] = comfy_api_latest

    folder_paths = types.ModuleType("folder_paths")
    folder_paths.base_path = os.path.dirname(user_dir)
    folder_paths.get_user_directory = lambda: user_dir
    mods["folder_paths"] = folder_paths

    nodes_mod = types.ModuleType("nodes")
    nodes_mod.NODE_CLASS_MAPPINGS = {
        "SamplerNode": MockSamplerNode,
        "V1ListNode": MockV1ListNode,
        "V3ListNode": MockV3ListNode,
        "V3ComboNode": MockV3ComboNode,
        "SWF_Subworkflow": MockNestedSubworkflow,
        "PrimitiveStringMultiline": MockPrimitiveStringMultiline,
        "Passthrough": MockPassthrough,
        "SWF_SubworkflowInput": MockBoundary,
        "SWF_SubworkflowOutput": MockBoundary,
        "SWF_SubworkflowModifier": MockBoundary,
        "SWF_SubworkflowOutputCollector": MockBoundary,
    }
    mods["nodes"] = nodes_mod
    aiohttp_mod = types.ModuleType("aiohttp")
    aiohttp_mod.web = types.SimpleNamespace(Request=object, json_response=lambda x: x)
    mods["aiohttp"] = aiohttp_mod
    return mods


class Slice2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.user_dir = os.path.join(cls._tmp.name, "user")
        os.makedirs(os.path.join(cls.user_dir, "default", "workflows"), exist_ok=True)

        cls._saved_modules = {}
        mocks = _make_comfy_mocks(cls.user_dir)
        for k, v in mocks.items():
            cls._saved_modules[k] = sys.modules.get(k)
            sys.modules[k] = v

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        parent = os.path.dirname(repo_root)
        pkg_name = os.path.basename(repo_root)
        if parent not in sys.path:
            sys.path.insert(0, parent)

        cls.wu = importlib.reload(importlib.import_module(f"{pkg_name}.workflow_utils"))
        cls.wn = importlib.reload(importlib.import_module(f"{pkg_name}.workflow_node"))
        cls.nd = importlib.reload(importlib.import_module(f"{pkg_name}.nodes"))

    @classmethod
    def tearDownClass(cls):
        for k, prev in cls._saved_modules.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev
        cls._tmp.cleanup()

    def test_01_deterministic_slot_ordering_ui_and_api(self):
        # UI format: nodes created out of order (id 1 has order 20, id 2 has order -5,
        # id 3 has legacy widgets_values without order -> default 0, id 4 has order 0)
        ui_wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": None}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["last", 20],
                },
                {
                    "id": 2,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": None}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["first", -5],
                },
                {
                    "id": 3,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": None}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["mid_legacy"],
                },
                {
                    "id": 4,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": None}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["mid_explicit_zero", 0],
                },
            ],
            "links": [],
        }
        info = self.wu.get_workflow_interface(ui_wf)
        self.assertEqual(
            [i["slot_name"] for i in info["inputs"]],
            ["first", "mid_legacy", "mid_explicit_zero", "last"],
        )
        self.assertEqual([i["order"] for i in info["inputs"]], [-5, 0, 0, 20])

        # API format ordering
        api_wf = {
            "1": {"class_type": "SWF_SubworkflowOutput", "inputs": {"slot_name": "second", "order": 10, "value": "b"}},
            "2": {"class_type": "SWF_SubworkflowOutput", "inputs": {"slot_name": "first", "order": 1, "value": "a"}},
        }
        api_info = self.wu.get_workflow_interface(api_wf)
        self.assertEqual([o["slot_name"] for o in api_info["outputs"]], ["first", "second"])

        # Boundary node schema declares optional `order`
        schema = self.nd.SubworkflowInput.define_schema()
        input_ids = [inp[2] for inp in schema.kw["inputs"]]
        self.assertEqual(input_ids, ["value", "slot_name", "order"])

    def test_02_boundary_nodes_inside_native_and_nested_subgraphs(self):
        inner_sg = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        outer_sg = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        wf = {
            "definitions": {
                "subgraphs": [
                    {
                        "id": inner_sg,
                        "inputNode": {"id": -10},
                        "inputs": [],
                        "outputs": [{"name": "out", "type": "STRING", "linkIds": [12]}],
                        "nodes": [
                            {
                                "id": 1,
                                "type": "SWF_SubworkflowInput",
                                "inputs": [{"name": "value", "type": "STRING", "link": None}],
                                "outputs": [{"name": "value", "type": "STRING", "links": [11]}],
                                "widgets_values": ["nested_prompt", 1],
                            },
                            {
                                "id": 2,
                                "type": "Passthrough",
                                "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": 11}],
                                "outputs": [{"name": "STRING", "type": "STRING", "links": [12, 13]}],
                                "widgets_values": [""],
                            },
                            {
                                "id": 3,
                                "type": "SWF_SubworkflowOutput",
                                "inputs": [{"name": "value", "type": "STRING", "link": 13}],
                                "outputs": [{"name": "value", "type": "STRING", "links": []}],
                                "widgets_values": ["nested_out", 2],
                            },
                        ],
                        "links": [
                            [11, 1, 0, 2, 0, "STRING"],
                            [12, 2, 0, -20, 0, "STRING"],
                            [13, 2, 0, 3, 0, "STRING"],
                        ],
                    },
                    {
                        "id": outer_sg,
                        "inputNode": {"id": -10},
                        "inputs": [],
                        "outputs": [],
                        "nodes": [
                            {
                                "id": 5,
                                "type": inner_sg,
                                "inputs": [],
                                "outputs": [{"name": "out", "type": "STRING", "links": [21]}],
                            },
                            {
                                "id": 6,
                                "type": "SWF_SubworkflowModifier",
                                "inputs": [{"name": "value", "type": "STRING", "link": 21}],
                                "outputs": [{"name": "value", "type": "STRING", "links": [22]}],
                                "widgets_values": ["sg_mod", 5],
                            },
                            {
                                "id": 7,
                                "type": "Passthrough",
                                "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": 22}],
                                "outputs": [{"name": "STRING", "type": "STRING", "links": [23]}],
                                "widgets_values": [""],
                            },
                            {
                                "id": 8,
                                "type": "SWF_SubworkflowOutput",
                                "inputs": [{"name": "value", "type": "STRING", "link": 23}],
                                "outputs": [{"name": "value", "type": "STRING", "links": []}],
                                "widgets_values": ["after_mod_out", 10],
                            },
                        ],
                        "links": [
                            [21, 5, 0, 6, 0, "STRING"],
                            [22, 6, 0, 7, 0, "STRING"],
                            [23, 7, 0, 8, 0, "STRING"],
                        ],
                    },
                ]
            },
            "nodes": [
                {
                    "id": 20,
                    "type": outer_sg,
                    "inputs": [],
                    "outputs": [],
                }
            ],
            "links": [],
        }

        info = self.wu.get_workflow_interface(wf)
        self.assertEqual([i["slot_name"] for i in info["inputs"]], ["nested_prompt", "sg_mod"])
        self.assertEqual([i["node_id"] for i in info["inputs"]], ["20:5:1", "20:6"])
        self.assertEqual([o["slot_name"] for o in info["outputs"]], ["nested_out", "after_mod_out"])
        self.assertEqual([m["slot_name"] for m in info["modifiers"]], ["sg_mod"])

        # Full expansion: outer input feeds nested_prompt and modified sg_mod
        out_refs, g = self.wu.build_expansion(
            wf,
            {"swf_in_0": "hello_from_outer", "swf_in_1": "modified_val"},
        )
        self.assertEqual(len(out_refs), 2)
        self.assertIn("20_5_2", g.nodes)
        self.assertEqual(g.nodes["20_5_2"].inputs["text"], "hello_from_outer")
        self.assertIn("20_7", g.nodes)
        self.assertEqual(g.nodes["20_7"].inputs["text"], "modified_val")
        # Boundary nodes themselves must NOT be registered in GraphBuilder
        for nid in ("20_5_1", "20_5_3", "20_6", "20_8"):
            self.assertNotIn(nid, g.nodes)

        # Modifier source expansion resolves the pre-modifier node 20_5_2 and prunes 20_7!
        mod_refs, mod_g = self.wu.build_modifier_source_expansion(wf, {})
        self.assertEqual(len(mod_refs), 1)
        collector_id = mod_refs[0][0]
        self.assertEqual(mod_g.nodes[collector_id].inputs["value"], ["20_5_2", 0])
        self.assertNotIn("20_7", mod_g.nodes)

    def test_03_per_slot_is_output_list_metadata(self):
        sg_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        wf = {
            "definitions": {
                "subgraphs": [
                    {
                        "id": sg_id,
                        "inputNode": {"id": -10},
                        "inputs": [],
                        "outputs": [{"name": "imgs", "type": "IMAGE", "linkIds": [1]}],
                        "nodes": [
                            {
                                "id": 1,
                                "type": "V3ListNode",
                                "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": None}],
                                "outputs": [
                                    {"name": "IMAGE", "type": "IMAGE", "links": [1]},
                                    {"name": "STRING", "type": "STRING", "links": []},
                                ],
                                "widgets_values": [""],
                            }
                        ],
                        "links": [[1, 1, 0, -20, 0, "IMAGE"]],
                    }
                ]
            },
            "nodes": [
                {
                    "id": 1,
                    "type": "V1ListNode",
                    "inputs": [{"name": "text", "type": "STRING", "widget": {"name": "text"}, "link": None}],
                    "outputs": [
                        {"name": "STRING", "type": "STRING", "links": [10]},
                        {"name": "INT", "type": "INT", "links": [11]},
                    ],
                    "widgets_values": [""],
                },
                {
                    "id": 2,
                    "type": "Passthrough",
                    "mode": 4,  # BYPASS around list output!
                    "inputs": [{"name": "text", "type": "STRING", "link": 10}],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [12]}],
                },
                {
                    "id": 3,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 12}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["v1_list_via_bypass", 1],
                },
                {
                    "id": 4,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "INT", "link": 11}],
                    "outputs": [{"name": "value", "type": "INT", "links": []}],
                    "widgets_values": ["v1_scalar", 2],
                },
                {
                    "id": 5,
                    "type": sg_id,
                    "inputs": [],
                    "outputs": [{"name": "imgs", "type": "IMAGE", "links": [13]}],
                },
                {
                    "id": 6,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "IMAGE", "link": 13}],
                    "outputs": [{"name": "value", "type": "IMAGE", "links": []}],
                    "widgets_values": ["v3_list_via_sg", 3],
                },
                {
                    "id": 7,
                    "type": "SWF_Subworkflow",
                    "inputs": [],
                    "outputs": [{"name": "out_0", "type": "STRING", "links": [14]}],
                    "widgets_values": ["inner.json", True],
                },
                {
                    "id": 8,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 14}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["nested_swf_scalar", 4],
                },
                {
                    "id": 9,
                    "type": "SWF_Subworkflow",
                    "inputs": [],
                    "outputs": [{"name": "out_0", "type": "STRING", "shape": 6, "links": [15]}],
                    "widgets_values": ["inner_list.json", True],
                },
                {
                    "id": 10,
                    "type": "SWF_SubworkflowOutput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 15}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["nested_swf_grid_shape", 5],
                },
            ],
            "links": [
                [10, 1, 0, 2, 0, "STRING"],
                [11, 1, 1, 4, 0, "INT"],
                [12, 2, 0, 3, 0, "STRING"],
                [13, 5, 0, 6, 0, "IMAGE"],
                [14, 7, 0, 8, 0, "STRING"],
                [15, 9, 0, 10, 0, "STRING"],
            ],
        }
        info = self.wu.get_workflow_interface(wf)
        by_name = {o["slot_name"]: o for o in info["outputs"]}
        self.assertTrue(by_name["v1_list_via_bypass"]["is_output_list"])
        self.assertFalse(by_name["v1_scalar"]["is_output_list"])
        self.assertTrue(by_name["v3_list_via_sg"]["is_output_list"])
        self.assertFalse(by_name["nested_swf_scalar"]["is_output_list"])
        self.assertTrue(by_name["nested_swf_grid_shape"]["is_output_list"])

        # API format list detection
        api_wf = {
            "1": {"class_type": "V3ListNode", "inputs": {"text": "x"}},
            "2": {"class_type": "SWF_SubworkflowOutput", "inputs": {"slot_name": "imgs", "value": ["1", 0]}},
            "3": {"class_type": "SWF_SubworkflowOutput", "inputs": {"slot_name": "txt", "value": ["1", 1]}},
        }
        api_by_name = {o["slot_name"]: o for o in self.wu.get_workflow_interface(api_wf)["outputs"]}
        self.assertTrue(api_by_name["imgs"]["is_output_list"])
        self.assertFalse(api_by_name["txt"]["is_output_list"])

    def test_04_inline_widget_metadata_and_overrides_for_all_primitive_types(self):
        wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": None}],
                    "outputs": [{"name": "value", "type": "STRING", "links": [1]}],
                    "widgets_values": ["prompt", 1],
                },
                {
                    "id": 2,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "INT", "link": None}],
                    "outputs": [{"name": "value", "type": "INT", "links": [2]}],
                    "widgets_values": ["steps", 2],
                },
                {
                    "id": 3,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "FLOAT", "link": None}],
                    "outputs": [{"name": "value", "type": "FLOAT", "links": [3]}],
                    "widgets_values": ["cfg", 3],
                },
                {
                    "id": 4,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "COMBO", "link": None}],
                    "outputs": [{"name": "value", "type": "COMBO", "links": [4]}],
                    "widgets_values": ["sampler", 4],
                },
                {
                    "id": 5,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "BOOLEAN", "link": None}],
                    "outputs": [{"name": "value", "type": "BOOLEAN", "links": [5]}],
                    "widgets_values": ["enabled", 5],
                },
                {
                    "id": 6,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "*", "link": None}],
                    "outputs": [{"name": "value", "type": "*", "links": [6]}],
                    "widgets_values": ["v3_mode", 6],
                },
                {
                    "id": 10,
                    "type": "SamplerNode",
                    "inputs": [
                        {"name": "prompt", "type": "STRING", "widget": {"name": "prompt"}, "link": 1},
                        {"name": "steps", "type": "INT", "widget": {"name": "steps"}, "link": 2},
                        {"name": "cfg", "type": "FLOAT", "widget": {"name": "cfg"}, "link": 3},
                        {"name": "sampler_name", "type": "COMBO", "widget": {"name": "sampler_name"}, "link": 4},
                        {"name": "enabled", "type": "BOOLEAN", "widget": {"name": "enabled"}, "link": 5},
                    ],
                    "outputs": [{"name": "LATENT", "type": "LATENT", "links": []}],
                    "widgets_values": ["a cat", 20, 7.5, "euler", True],
                },
                {
                    "id": 11,
                    "type": "V3ComboNode",
                    "inputs": [
                        {"name": "mode", "type": "COMBO", "widget": {"name": "mode"}, "link": 6},
                    ],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": []}],
                    "widgets_values": ["balanced"],
                },
            ],
            "links": [
                [1, 1, 0, 10, 0, "STRING"],
                [2, 2, 0, 10, 1, "INT"],
                [3, 3, 0, 10, 2, "FLOAT"],
                [4, 4, 0, 10, 3, "COMBO"],
                [5, 5, 0, 10, 4, "BOOLEAN"],
                [6, 6, 0, 11, 0, "COMBO"],
            ],
        }

        info = self.wu.get_workflow_interface(wf)
        by_name = {i["slot_name"]: i for i in info["inputs"]}

        self.assertTrue(by_name["prompt"].get("multiline"))
        self.assertEqual(by_name["prompt"]["default"], "a cat")
        self.assertEqual(by_name["steps"]["min"], 1)
        self.assertEqual(by_name["steps"]["max"], 100)
        self.assertEqual(by_name["cfg"]["step"], 0.5)
        self.assertEqual(by_name["sampler"]["options"], ["euler", "dpmpp_2m", "uni_pc"])
        self.assertEqual(by_name["sampler"]["default"], "euler")
        self.assertIs(by_name["enabled"]["default"], True)
        self.assertEqual(by_name["v3_mode"]["type"], "COMBO")
        self.assertEqual(by_name["v3_mode"]["options"], ["fast", "balanced", "quality"])
        self.assertEqual(by_name["v3_mode"]["default"], "balanced")

        # Verify _apply_primitive_overrides coerces & applies all 5 types, while linked takes priority
        effective = self.wn._apply_primitive_overrides(
            wf,
            {
                "swf_in_0": None,
                "swf_override_0": {"use": True, "val": "line1\nline2"},
                "swf_in_1": 99,  # connected takes priority over override!
                "swf_override_1": {"use": True, "val": 12},
                "swf_override_2": {"use": True, "val": "4.25"},
                "swf_override_3": {"use": True, "val": "dpmpp_2m"},
                "swf_override_4": {"use": True, "val": False},
                "swf_override_5": {"use": False, "val": "fast"},  # disabled
            },
        )
        self.assertEqual(effective["swf_in_0"], "line1\nline2")
        self.assertEqual(effective["swf_in_1"], 99)
        self.assertEqual(effective["swf_in_2"], 4.25)
        self.assertEqual(effective["swf_in_3"], "dpmpp_2m")
        self.assertIs(effective["swf_in_4"], False)
        self.assertNotIn("swf_in_5", effective)



    def test_05_order_parsed_when_inputs_has_optional_order_without_slot_name(self):
        # Real ComfyUI UI JSON: optional `order` appears in node["inputs"] with
        # widget metadata while required `slot_name` does NOT appear in node["inputs"].
        ui_wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [
                        {"name": "value", "type": "INT", "link": None},
                        {"name": "order", "type": "INT", "shape": 7, "widget": {"name": "order"}, "link": None},
                    ],
                    "outputs": [{"name": "value", "type": "INT", "links": []}],
                    "widgets_values": ["batch", 40],
                },
                {
                    "id": 5,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [
                        {"name": "value", "type": "STRING", "link": None},
                        {"name": "order", "type": "INT", "shape": 7, "widget": {"name": "order"}, "link": None},
                    ],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["prompt", 10],
                },
                {
                    "id": 9,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [
                        {"name": "value", "type": "INT", "link": None},
                        {"name": "slot_name", "type": "STRING", "widget": {"name": "slot_name"}, "link": None},
                        {"name": "order", "type": "INT", "shape": 7, "widget": {"name": "order"}, "link": None},
                    ],
                    "outputs": [{"name": "value", "type": "INT", "links": []}],
                    "widgets_values": ["seed", 20],
                },
                {
                    "id": 12,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [
                        {"name": "value", "type": "INT", "link": None},
                        {"name": "order", "type": "INT", "shape": 7, "widget": {"name": "order"}, "link": None},
                    ],
                    "outputs": [{"name": "value", "type": "INT", "links": []}],
                    "widgets_values": ["0", 0],
                },
            ],
            "links": [],
        }
        info = self.wu.get_workflow_interface(ui_wf)
        self.assertEqual(
            [(i["slot_name"], i["order"]) for i in info["inputs"]],
            [("0", 0), ("prompt", 10), ("seed", 20), ("batch", 40)],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
