"""
Automated unit tests for Slice 4 (Single Native ComfyUI Widgets & Slot Labels):
- `has_fallback` and `schema_default` distinction on SubworkflowInput slots
  (static primitive fallback vs dynamic inner node fallback vs no fallback)
- `_apply_primitive_overrides()` with single native widget values
  (INT, FLOAT, STRING, BOOLEAN, COMBO), "(inner fallback)" sentinel,
  empty STRING / baseline numeric deferral, connected-input precedence,
  and backwards compatibility with legacy {"use", "val"} objects
- Frontend js/subworkflow.js contract checks (native addWidget / ComfyWidgets,
  localized_name on inputs & outputs, right-click reset shortcut)
"""
import importlib
import os
import sys
import tempfile
import types
import unittest


def _make_mocks(user_dir: str):
    class FakeGBNode:
        def __init__(self, class_type, id):
            self.class_type = class_type
            self.id = id
            self.inputs = {}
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

    io_mod = types.SimpleNamespace(
        ComfyNode=object,
        Schema=lambda **kw: types.SimpleNamespace(kw=kw),
        NodeOutput=FakeNodeOutput,
        MatchType=type("MatchType", (FakeIOType,), {}),
        AnyType=type("AnyType", (FakeIOType,), {}),
        Int=type("Int", (FakeIOType,), {}),
        String=type("String", (FakeIOType,), {}),
        Boolean=type("Boolean", (FakeIOType,), {}),
        Combo=type("Combo", (FakeIOType,), {}),
        Hidden=types.SimpleNamespace(prompt="PROMPT", unique_id="UNIQUE_ID", dynprompt="DYNPROMPT"),
    )

    class MockConsumer:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {
                "required": {
                    "prompt": ("STRING", {"multiline": True, "default": "schema_prompt"}),
                    "steps": ("INT", {"default": 20, "min": 1, "max": 100}),
                    "cfg": ("FLOAT", {"default": 7.5, "min": 0.0, "max": 30.0}),
                    "sampler": (["euler", "dpmpp_2m"], {"default": "euler"}),
                    "flag": ("BOOLEAN", {"default": True}),
                }
            }

    class MockDynamicGenerator:
        RETURN_TYPES = ("STRING", "INT", "BOOLEAN")
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {}}

    class MockPrimitiveInt:
        RETURN_TYPES = ("INT",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"value": ("INT", {"default": 0})}}

    class MockPrimitiveString:
        RETURN_TYPES = ("STRING",)
        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"value": ("STRING", {"default": ""})}}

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
        "Consumer": MockConsumer,
        "DynamicGenerator": MockDynamicGenerator,
        "PrimitiveInt": MockPrimitiveInt,
        "PrimitiveString": MockPrimitiveString,
        "PrimitiveBoolean": MockPrimitiveBoolean,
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


class NativeWidgetOverrideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.user_dir = os.path.join(cls._tmp.name, "user")
        os.makedirs(os.path.join(cls.user_dir, "default", "workflows"), exist_ok=True)
        cls._saved = {}
        for k, v in _make_mocks(cls.user_dir).items():
            cls._saved[k] = sys.modules.get(k)
            sys.modules[k] = v

        cls.repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        parent = os.path.dirname(cls.repo_root)
        pkg = os.path.basename(cls.repo_root)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        cls.wu = importlib.reload(importlib.import_module(f"{pkg}.workflow_utils"))
        cls.wn = importlib.reload(importlib.import_module(f"{pkg}.workflow_node"))

    @classmethod
    def tearDownClass(cls):
        for k, prev in cls._saved.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev
        cls._tmp.cleanup()

    def test_01_static_vs_dynamic_vs_no_fallback_metadata(self):
        wf = {
            "nodes": [
                # 1: Dynamic generator (not a primitive) feeding prompt, steps, flag
                {
                    "id": 1,
                    "type": "DynamicGenerator",
                    "inputs": [],
                    "outputs": [
                        {"name": "STRING", "type": "STRING", "links": [10]},
                        {"name": "INT", "type": "INT", "links": [11]},
                        {"name": "BOOLEAN", "type": "BOOLEAN", "links": [12]},
                    ],
                },
                # 2: Static primitive string
                {
                    "id": 2,
                    "type": "PrimitiveString",
                    "inputs": [],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [13]}],
                    "widgets_values": ["static_inner_text"],
                },
                # 3: Static primitive int
                {
                    "id": 3,
                    "type": "PrimitiveInt",
                    "inputs": [],
                    "outputs": [{"name": "INT", "type": "INT", "links": [14]}],
                    "widgets_values": [32],
                },
                # Boundary inputs:
                # 10: dynamic STRING fallback
                {
                    "id": 10,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 10}],
                    "outputs": [{"name": "value", "type": "STRING", "links": [20]}],
                    "widgets_values": ["dyn_prompt", 1],
                },
                # 11: dynamic INT fallback
                {
                    "id": 11,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "INT", "link": 11}],
                    "outputs": [{"name": "value", "type": "INT", "links": [21]}],
                    "widgets_values": ["dyn_steps", 2],
                },
                # 12: dynamic BOOLEAN fallback
                {
                    "id": 12,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "BOOLEAN", "link": 12}],
                    "outputs": [{"name": "value", "type": "BOOLEAN", "links": [22]}],
                    "widgets_values": ["dyn_flag", 3],
                },
                # 13: static STRING fallback
                {
                    "id": 13,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "STRING", "link": 13}],
                    "outputs": [{"name": "value", "type": "STRING", "links": []}],
                    "widgets_values": ["static_prompt", 4],
                },
                # 14: static INT fallback
                {
                    "id": 14,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "INT", "link": 14}],
                    "outputs": [{"name": "value", "type": "INT", "links": []}],
                    "widgets_values": ["static_steps", 5],
                },
                # 15: NO fallback COMBO
                {
                    "id": 15,
                    "type": "SWF_SubworkflowInput",
                    "inputs": [{"name": "value", "type": "COMBO", "link": None}],
                    "outputs": [{"name": "value", "type": "COMBO", "links": [23]}],
                    "widgets_values": ["no_fb_sampler", 6],
                },
                # Consumer providing schema defaults
                {
                    "id": 30,
                    "type": "Consumer",
                    "inputs": [
                        {"name": "prompt", "type": "STRING", "widget": {"name": "prompt"}, "link": 20},
                        {"name": "steps", "type": "INT", "widget": {"name": "steps"}, "link": 21},
                        {"name": "cfg", "type": "FLOAT", "widget": {"name": "cfg"}, "link": None},
                        {"name": "sampler", "type": "COMBO", "widget": {"name": "sampler"}, "link": 23},
                        {"name": "flag", "type": "BOOLEAN", "widget": {"name": "flag"}, "link": 22},
                    ],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": []}],
                    "widgets_values": ["schema_prompt", 20, 7.5, "euler", True],
                },
            ],
            "links": [
                [10, 1, 0, 10, 0, "STRING"],
                [11, 1, 1, 11, 0, "INT"],
                [12, 1, 2, 12, 0, "BOOLEAN"],
                [13, 2, 0, 13, 0, "STRING"],
                [14, 3, 0, 14, 0, "INT"],
                [20, 10, 0, 30, 0, "STRING"],
                [21, 11, 0, 30, 1, "INT"],
                [22, 12, 0, 30, 4, "BOOLEAN"],
                [23, 15, 0, 30, 3, "COMBO"],
            ],
        }
        info = self.wu.get_workflow_interface(wf)
        by_name = {i["slot_name"]: i for i in info["inputs"]}

        # Dynamic fallbacks: has_fallback=True, default=None, schema_default preserved
        self.assertTrue(by_name["dyn_prompt"]["has_fallback"])
        self.assertIsNone(by_name["dyn_prompt"]["default"])
        self.assertEqual(by_name["dyn_prompt"]["schema_default"], "schema_prompt")
        self.assertTrue(by_name["dyn_prompt"].get("multiline"))

        self.assertTrue(by_name["dyn_steps"]["has_fallback"])
        self.assertIsNone(by_name["dyn_steps"]["default"])
        self.assertEqual(by_name["dyn_steps"]["schema_default"], 20)

        self.assertTrue(by_name["dyn_flag"]["has_fallback"])
        self.assertIsNone(by_name["dyn_flag"]["default"])

        # Static fallbacks: has_fallback=True, default = literal
        self.assertTrue(by_name["static_prompt"]["has_fallback"])
        self.assertEqual(by_name["static_prompt"]["default"], "static_inner_text")
        self.assertTrue(by_name["static_steps"]["has_fallback"])
        self.assertEqual(by_name["static_steps"]["default"], 32)

        # No fallback: has_fallback=False, default populated from schema_default
        self.assertFalse(by_name["no_fb_sampler"]["has_fallback"])
        self.assertEqual(by_name["no_fb_sampler"]["default"], "euler")

        # 1) Untouched / fallback values defer to inner workflow for fallback inputs,
        #    while no-fallback input still passes its value
        eff_default = self.wn._apply_primitive_overrides(
            wf,
            {
                "swf_override_0": "",                    # empty string -> dyn_prompt fallback
                "swf_override_1": 20,                    # matches schema_default -> dyn_steps fallback
                "swf_override_2": "(inner fallback)",    # sentinel -> dyn_flag fallback
                "swf_override_3": "static_inner_text",   # matches static default -> fallback
                "swf_override_4": 32,                    # matches static default -> fallback
                "swf_override_5": "euler",               # no fallback -> passed through!
            },
        )
        for k in ("swf_in_0", "swf_in_1", "swf_in_2", "swf_in_3", "swf_in_4"):
            self.assertNotIn(k, eff_default, f"{k} should defer to inner fallback")
        self.assertEqual(eff_default["swf_in_5"], "euler")

        # 2) Edited native values override inner workflow, while connected slot wins
        eff_edited = self.wn._apply_primitive_overrides(
            wf,
            {
                "swf_override_0": "custom prompt",
                "swf_override_1": 55,
                "swf_override_2": "false",
                "swf_in_3": "wired_external_string",     # external link takes precedence!
                "swf_override_3": "ignored_widget_text",
                "swf_override_4": 12,
                "swf_override_5": "dpmpp_2m",
            },
        )
        self.assertEqual(eff_edited["swf_in_0"], "custom prompt")
        self.assertEqual(eff_edited["swf_in_1"], 55)
        self.assertIs(eff_edited["swf_in_2"], False)
        self.assertEqual(eff_edited["swf_in_3"], "wired_external_string")
        self.assertEqual(eff_edited["swf_in_4"], 12)
        self.assertEqual(eff_edited["swf_in_5"], "dpmpp_2m")

        # 3) Legacy {"use": bool, "val": ...} format remains supported
        eff_legacy = self.wn._apply_primitive_overrides(
            wf,
            {
                "swf_override_3": {"use": True, "val": "legacy_override"},
                "swf_override_4": {"use": False, "val": 999},
            },
        )
        self.assertEqual(eff_legacy["swf_in_3"], "legacy_override")
        self.assertNotIn("swf_in_4", eff_legacy)

    def test_02_frontend_uses_native_widgets_and_localized_names(self):
        js_path = os.path.join(self.repo_root, "js", "subworkflow.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        self.assertNotIn('type: "swf_override"', js)
        self.assertIn("node.addWidget(", js)
        self.assertIn("ComfyWidgets.STRING(", js)
        self.assertIn("localized_name", js)
        self.assertIn("Reset inputs to inner defaults", js)
        self.assertIn('SWF_FALLBACK_SENTINEL = "(inner fallback)"', js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
