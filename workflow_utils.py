"""
Utilities for loading and processing ComfyUI workflows.
Supports both UI format (saved normally via Ctrl+S) and API format.
"""
import hashlib
import json
import logging
import os
import random
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from comfy_execution.graph_utils import GraphBuilder
from .debug_utils import configure_logger

log = configure_logger("ComfyUI-Subworkflow")

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)

SWF_SUBWORKFLOW_INPUT = "SWF_SubworkflowInput"
SWF_SUBWORKFLOW_OUTPUT = "SWF_SubworkflowOutput"
SWF_SUBWORKFLOW_MODIFIER = "SWF_SubworkflowModifier"
SWF_SUBWORKFLOW_OUTPUT_COLLECTOR = "SWF_SubworkflowOutputCollector"
PLACEHOLDER = ""
MAX_URL_WORKFLOW_BYTES = 50 * 1024 * 1024
URL_WORKFLOW_TIMEOUT = 20

_SCALAR_WIDGET_TYPES = {"COMBO", "INT", "FLOAT", "STRING", "BOOLEAN"}
_V3_DYNAMIC_COMBO_TYPE = "COMFY_DYNAMICCOMBO_V3"
_V3_AUTOGROW_TYPE = "COMFY_AUTOGROW_V3"
_V3_WIDGET_TYPES = _SCALAR_WIDGET_TYPES | {_V3_DYNAMIC_COMBO_TYPE}
_CONTROL_AFTER_GENERATE_VALUES = {"fixed", "increment", "decrement", "randomize"}
_WIDGET_OPT_KEYS = {
    "default",
    "options",
    "multiline",
    "min",
    "max",
    "step",
    "control_after_generate",
    "dynamicPrompts",
}


def _user_base_dir() -> str:
    import folder_paths

    get_user_dir = getattr(folder_paths, "get_user_directory", None)
    if callable(get_user_dir):
        try:
            user_dir = get_user_dir()
            if user_dir:
                return user_dir
        except Exception:
            pass
    return os.path.join(folder_paths.base_path, "user")


def _workflows_dir(user_id: str | None = None) -> str:
    user_root = os.path.realpath(_user_base_dir())
    effective_user = (user_id or "default").strip() or "default"
    if (
        "\x00" in effective_user
        or os.path.sep in effective_user
        or (os.path.altsep and os.path.altsep in effective_user)
        or effective_user in {".", ".."}
    ):
        raise ValueError(f"Invalid ComfyUI user_id: {user_id!r}")
    user_dir = os.path.realpath(os.path.join(user_root, effective_user))
    if os.path.commonpath([user_root, user_dir]) != user_root:
        raise ValueError(f"Invalid ComfyUI user_id: {user_id!r}")
    return os.path.join(user_dir, "workflows")


def resolve_workflow_file_path(filename: str, user_id: str | None = None) -> str:
    """
    Resolve a workflow filename strictly inside the user's workflows directory,
    blocking path traversal (e.g. '..' segments or absolute paths).
    """
    if not isinstance(filename, str) or not filename.strip() or "\x00" in filename:
        raise ValueError("Invalid workflow filename.")
    if os.path.isabs(filename):
        raise ValueError(f"Workflow path must be relative: {filename!r}")
    workflows_root = os.path.realpath(_workflows_dir(user_id))
    candidate = os.path.realpath(os.path.join(workflows_root, filename))
    try:
        inside = os.path.commonpath([workflows_root, candidate]) == workflows_root
    except ValueError:
        inside = False
    if not inside or candidate == workflows_root:
        raise ValueError(f"Workflow path escapes workflows directory: {filename!r}")
    return candidate


def list_workflow_files(user_id: str | None = None) -> list[str]:
    d = _workflows_dir(user_id)
    files = []
    if os.path.isdir(d):
        for root, _, fnames in os.walk(d):
            for f in fnames:
                if f.endswith(".json"):
                    rel = os.path.relpath(os.path.join(root, f), d)
                    files.append(rel.replace(os.sep, "/"))
    result = [PLACEHOLDER] + sorted(files)
    log.debug("[Subworkflow] discovered %d workflow file(s) in %s", len(files), d)
    return result


def get_workflow_file_fingerprint(filename: str, user_id: str | None = None) -> str:
    """Return a SHA-256 hex digest of a workflow file's raw contents."""
    path = resolve_workflow_file_path(filename, user_id=user_id)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_workflow_data_fingerprint(data: dict) -> str:
    """Return a deterministic SHA-256 hex digest of a parsed workflow dict."""
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_workflow_file(filename: str, user_id: str | None = None) -> dict:
    path = resolve_workflow_file_path(filename, user_id=user_id)
    log.debug("[Subworkflow] loading workflow file %r", filename)
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    log.debug(
        "[Subworkflow] loaded workflow file %r format=%s top_level_keys=%s",
        filename,
        "UI" if is_ui_format(data) else "API",
        sorted(data.keys())[:12],
    )
    return data


def load_workflow_url(url: str, verify_ssl: bool = True) -> dict:
    log.debug("[Subworkflow] URL loader entered with url=%r verify_ssl=%s", url, verify_ssl)
    parsed = urllib.parse.urlparse(url)
    log.debug(
        "[Subworkflow] URL loader parsed scheme=%r netloc=%r path=%r query_present=%s",
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        bool(parsed.query),
    )
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        log.warning("[Subworkflow] URL loader rejecting invalid absolute URL %r", url)
        raise ValueError("Workflow URL must be an absolute http:// or https:// URL.")

    log.debug(
        "[Subworkflow] URL loader opening URL %r timeout=%s max_bytes=%s verify_ssl=%s",
        url,
        URL_WORKFLOW_TIMEOUT,
        MAX_URL_WORKFLOW_BYTES,
        verify_ssl,
    )
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ComfyUI-Subworkflow/1.0"},
    )
    context = None if verify_ssl else ssl._create_unverified_context()
    if not verify_ssl:
        log.warning("[Subworkflow] URL loader SSL certificate verification disabled for %r", url)
    try:
        with urllib.request.urlopen(request, timeout=URL_WORKFLOW_TIMEOUT, context=context) as response:
            status = getattr(response, "status", 200)
            log.debug(
                "[Subworkflow] URL loader response opened status=%s content_type=%r content_length=%r final_url=%r",
                status,
                response.headers.get("Content-Type"),
                response.headers.get("Content-Length"),
                response.geturl(),
            )
            if status < 200 or status >= 300:
                log.warning("[Subworkflow] URL loader rejecting HTTP status %s for %r", status, url)
                raise ValueError(f"Workflow URL returned HTTP {status}.")

            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_URL_WORKFLOW_BYTES:
                log.warning(
                    "[Subworkflow] URL loader rejecting oversized Content-Length=%s for %r",
                    content_length,
                    url,
                )
                raise ValueError(
                    f"Workflow URL response is too large "
                    f"({content_length} bytes; limit {MAX_URL_WORKFLOW_BYTES})."
                )

            raw = response.read(MAX_URL_WORKFLOW_BYTES + 1)
            log.debug("[Subworkflow] URL loader read %d byte(s) from %r", len(raw), url)
    except urllib.error.HTTPError as e:
        log.warning("[Subworkflow] URL loader HTTPError for %r: %s", url, e)
        raise ValueError(f"Workflow URL returned HTTP {e.code}.") from e
    except urllib.error.URLError as e:
        log.warning("[Subworkflow] URL loader URLError for %r: %s", url, e)
        raise ValueError(f"Failed to load workflow URL: {e.reason}") from e

    if len(raw) > MAX_URL_WORKFLOW_BYTES:
        log.warning("[Subworkflow] URL loader rejecting oversized body for %r", url)
        raise ValueError(
            f"Workflow URL response is too large "
            f"(limit {MAX_URL_WORKFLOW_BYTES} bytes)."
        )

    log.debug("[Subworkflow] URL loader decoding JSON from %r", url)
    data = json.loads(raw.decode("utf-8"))
    log.debug(
        "[Subworkflow] loaded workflow URL %r format=%s top_level_keys=%s",
        url,
        "UI" if is_ui_format(data) else "API",
        sorted(data.keys())[:12],
    )
    return data


def load_workflow(filename: str) -> dict:
    return load_workflow_file(filename)


def is_ui_format(data: dict) -> bool:
    return "nodes" in data


_LITEGRAPH_GRID_SHAPE = 6
_SUBWORKFLOW_WRAPPER_TYPES = {
    "SWF_Subworkflow",
    "SWF_SubworkflowFromURL",
    "SWF_SubworkflowModifierSource",
    "SWF_SubworkflowModifierSourceFromURL",
}
_BOUNDARY_NODE_TYPES = {
    SWF_SUBWORKFLOW_INPUT,
    SWF_SUBWORKFLOW_OUTPUT,
    SWF_SUBWORKFLOW_MODIFIER,
}


def _sort_key(node_id: str):
    parts = str(node_id).split(":")
    key = []
    for part in parts:
        try:
            key.append((0, int(part)))
        except (ValueError, TypeError):
            key.append((1, part))
    return tuple(key)


def _slot_sort_key(item: dict, id_key: str = "node_id"):
    try:
        order = int(item.get("order", 0))
    except (TypeError, ValueError):
        order = 0
    return (order, _sort_key(item[id_key]))


# ---------------------------------------------------------------------------
# I/O discovery
# ---------------------------------------------------------------------------

def get_workflow_io(data: dict) -> tuple[list[dict], list[dict]]:
    """
    Return the public outer-node inputs/outputs for a workflow.
    """
    info = get_workflow_interface(data)
    log.debug(
        "[Subworkflow] workflow public I/O discovered inputs=%s outputs=%s modifiers=%s",
        info["inputs"],
        info["outputs"],
        info["modifiers"],
    )
    return info["inputs"], info["outputs"]


def get_workflow_interface(data: dict) -> dict:
    """
    Return the boundary analysis for a workflow.

    Keys:
      raw_inputs/raw_outputs: every boundary node participating in expansion
      inputs/outputs: public sockets for the main outer Subworkflow node
      modifiers: modifier bridges exposed through Subworkflow Modifier Source
    """
    if is_ui_format(data):
        raw_inputs, raw_outputs, explicit_modifiers = _discover_workflow_io_ui(data)
    else:
        raw_inputs, raw_outputs, explicit_modifiers = _discover_workflow_io_api(data)
    return _analyze_workflow_io(raw_inputs, raw_outputs, explicit_modifiers)


def _copy_slot_info(slot: dict) -> dict:
    result = {
        "node_id": slot["node_id"],
        "slot_name": slot["slot_name"],
        "type": slot.get("type") or "*",
        "order": int(slot.get("order", 0)),
    }
    for optional_key in (
        "default",
        "schema_default",
        "has_fallback",
        "options",
        "multiline",
        "min",
        "max",
        "step",
        "is_output_list",
    ):
        if optional_key in slot:
            result[optional_key] = slot[optional_key]
    return result


def _analyze_workflow_io(
    raw_inputs: list[dict],
    raw_outputs: list[dict],
    explicit_modifiers: list[dict],
) -> dict:
    modifiers_by_output_node: dict[str, dict] = {}

    for item in explicit_modifiers:
        mod_entry = {
            "slot_name": item["slot_name"],
            "type": item.get("type") or "*",
            "order": int(item.get("order", 0)),
            "input_node_id": item["input_node_id"],
            "output_node_id": item["output_node_id"],
            "is_output_list": bool(item.get("is_output_list", False)),
        }
        modifiers_by_output_node[item["output_node_id"]] = mod_entry

    modifiers = sorted(
        modifiers_by_output_node.values(),
        key=lambda item: (_slot_sort_key(item, "output_node_id"), item["slot_name"]),
    )
    modifier_output_ids = {item["output_node_id"] for item in modifiers}

    public_inputs = [_copy_slot_info(item) for item in raw_inputs]
    public_outputs = [
        _copy_slot_info(item)
        for item in raw_outputs
        if item["node_id"] not in modifier_output_ids
    ]

    return {
        "raw_inputs": [_copy_slot_info(item) for item in raw_inputs],
        "raw_outputs": [_copy_slot_info(item) for item in raw_outputs],
        "inputs": public_inputs,
        "outputs": public_outputs,
        "modifiers": modifiers,
    }


_CORE_PRIMITIVE_NODE_TYPES = {
    "PrimitiveInt",
    "PrimitiveFloat",
    "PrimitiveString",
    "PrimitiveStringMultiline",
    "PrimitiveBoolean",
    "PrimitiveNode",
}


def _coerce_primitive_default(raw, slot_type: str):
    if raw is None:
        return None
    if slot_type == "INT":
        if isinstance(raw, bool):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    if slot_type == "FLOAT":
        if isinstance(raw, bool):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None
    if slot_type == "BOOLEAN":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in {"true", "1", "yes", "on"}:
                return True
            if low in {"false", "0", "no", "off"}:
                return False
        if isinstance(raw, (int, float)):
            return bool(raw)
        return None
    if slot_type == "STRING":
        return str(raw)
    if slot_type == "COMBO":
        return raw
    return None


def _extract_core_primitive_node_value(node: dict):
    """
    Extract a literal widget value from a backend ComfyUI primitive node
    (e.g. PrimitiveInt, PrimitiveFloat, PrimitiveString, PrimitiveBoolean)
    when it has no linked inputs.
    """
    if _is_muted_node(node) or _is_bypassed_node(node):
        return None
    if _node_has_linked_inputs(node):
        return None
    class_type = _node_class_type(node)
    if not class_type:
        return None
    if class_type not in _CORE_PRIMITIVE_NODE_TYPES and not class_type.startswith("Primitive"):
        return None
    outputs = node.get("outputs") or []
    if outputs and len(outputs) != 1:
        return None

    named = node.get("widgets_values_named")
    if isinstance(named, dict) and named:
        if "value" in named:
            return named["value"]
        if len(named) == 1:
            return next(iter(named.values()))

    widgets_values = node.get("widgets_values")
    if isinstance(widgets_values, dict):
        if "value" in widgets_values:
            return widgets_values["value"]
        if len(widgets_values) == 1:
            return next(iter(widgets_values.values()))
        return None
    if isinstance(widgets_values, list) and widgets_values:
        resolved = _get_widget_values(
            class_type,
            set(),
            widgets_values,
            node.get("inputs") or [],
            widgets_values_named=named,
        )
        if "value" in resolved:
            return resolved["value"]
        if len(resolved) == 1:
            return next(iter(resolved.values()))
        return widgets_values[0]
    return None


def _boundary_slot_name(node: dict, fallback: str) -> str:
    named = node.get("widgets_values_named")
    if isinstance(named, dict) and named.get("slot_name"):
        return str(named["slot_name"])
    widgets = node.get("widgets_values") or []
    if isinstance(widgets, list) and widgets:
        return str(widgets[0])
    if isinstance(widgets, dict):
        return str(widgets.get("slot_name") or widgets.get("value") or fallback)
    return fallback


def _parse_int_order(val) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if s and s.lstrip("+-").isdigit():
            return int(s)
    return None


def _boundary_slot_order(node: dict) -> int:
    named = node.get("widgets_values_named")
    if isinstance(named, dict) and "order" in named:
        parsed = _parse_int_order(named["order"])
        if parsed is not None:
            return parsed

    widgets = node.get("widgets_values")
    if isinstance(widgets, dict) and "order" in widgets:
        parsed = _parse_int_order(widgets["order"])
        if parsed is not None:
            return parsed

    if isinstance(widgets, list):
        # ComfyUI serializes optional widget inputs (`order`) in node["inputs"]
        # while omitting required non-converted widgets (`slot_name`). Only use
        # node["inputs"] widget positions when `slot_name` is also listed there,
        # otherwise index 0 would mistakenly read `slot_name` instead of `order`.
        widget_inputs = [
            inp for inp in (node.get("inputs") or [])
            if isinstance(inp.get("widget"), dict) and inp["widget"].get("name")
        ]
        widget_input_names = {
            inp.get("name") or inp["widget"].get("name")
            for inp in widget_inputs
        }
        if "slot_name" in widget_input_names and "order" in widget_input_names:
            w_idx = 0
            for inp in widget_inputs:
                wname = inp.get("name") or inp["widget"].get("name")
                if w_idx >= len(widgets):
                    break
                if wname == "order":
                    parsed = _parse_int_order(widgets[w_idx])
                    return parsed if parsed is not None else 0
                in_type = _widget_input_type(inp)
                has_ctrl = _looks_like_control_after_generate(in_type, widgets, w_idx)
                w_idx += 2 if has_ctrl else 1

        # Standard positional layout for boundary nodes: [slot_name, order, ...]
        if len(widgets) >= 2:
            parsed = _parse_int_order(widgets[1])
            if parsed is not None:
                return parsed
    return 0


def _boundary_output_type(node: dict) -> str:
    outputs = node.get("outputs") or []
    if outputs and isinstance(outputs[0], dict):
        return outputs[0].get("type") or "*"
    return "*"


def _boundary_value_input_type(node: dict) -> str:
    for inp in node.get("inputs") or []:
        if inp.get("name") == "value":
            return inp.get("type") or "*"
    return "*"


def _is_api_link(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], (str, int))
        and isinstance(value[1], (int, float))
    )


def _normalize_inferred_type(raw_type) -> str | None:
    if isinstance(raw_type, list):
        return "COMBO"
    if isinstance(raw_type, str) and raw_type and raw_type != "*":
        return raw_type
    return None


def _lookup_node_input_spec(class_type: str, input_name: str) -> tuple[str | None, dict]:
    """
    Return `(normalized_type, opts)` for an input on a registered node class,
    supporting V1 inputs, legacy list-based combos, V3 schemas, DynamicCombo
    dotted sub-inputs, and Autogrow slots.
    """
    try:
        import nodes as _comfy_nodes
    except Exception:
        return None, {}
    cls = _comfy_nodes.NODE_CLASS_MAPPINGS.get(class_type)
    if cls is None:
        return None, {}
    input_types = _get_node_input_types(cls)
    if not input_types:
        return None, {}

    def _normalize_spec(in_type, opts: dict) -> tuple[str | None, dict]:
        merged_opts = dict(opts) if isinstance(opts, dict) else {}
        if isinstance(in_type, list):
            merged_opts.setdefault("options", list(in_type))
            return "COMBO", merged_opts
        return _normalize_inferred_type(in_type), merged_opts

    def _find_in(container: dict, target_name: str):
        for cat in ("required", "optional"):
            cat_map = container.get(cat)
            if not isinstance(cat_map, dict):
                continue
            if target_name in cat_map:
                unpacked = _unpack_type_def(cat_map[target_name])
                if unpacked is not None:
                    return _normalize_spec(unpacked[0], unpacked[1])
            if "." in target_name:
                head, tail = target_name.split(".", 1)
                if head in cat_map:
                    unpacked = _unpack_type_def(cat_map[head])
                    if unpacked is not None:
                        in_type, opts = unpacked
                        if in_type == _V3_AUTOGROW_TYPE:
                            tmpl = _autogrow_template_type_def(opts)
                            if tmpl is not None:
                                return _normalize_spec(tmpl[0], tmpl[1])
                        elif in_type == _V3_DYNAMIC_COMBO_TYPE:
                            for opt in opts.get("options") or []:
                                found_t, found_opts = _find_in(_dynamic_combo_option_inputs(opt), tail)
                                if found_t or found_opts:
                                    return found_t, found_opts
        return None, {}

    return _find_in(input_types, input_name)


def _lookup_node_input_type(class_type: str, input_name: str) -> str | None:
    inferred, _ = _lookup_node_input_spec(class_type, input_name)
    return inferred


def _lookup_node_output_type(class_type: str, slot_index: int) -> str | None:
    try:
        import nodes as _comfy_nodes
    except Exception:
        return None
    cls = _comfy_nodes.NODE_CLASS_MAPPINGS.get(class_type)
    if cls is None:
        return None

    ret_types = getattr(cls, "RETURN_TYPES", None)
    if isinstance(ret_types, (list, tuple)) and 0 <= slot_index < len(ret_types):
        found = _normalize_inferred_type(ret_types[slot_index])
        if found:
            return found

    get_schema = getattr(cls, "GET_SCHEMA", None)
    if callable(get_schema):
        try:
            schema = get_schema()
            outputs = getattr(schema, "outputs", None)
            if isinstance(outputs, (list, tuple)) and 0 <= slot_index < len(outputs):
                out_spec = outputs[slot_index]
                io_type = getattr(out_spec, "io_type", None) or (
                    out_spec.as_dict().get("type") if hasattr(out_spec, "as_dict") else None
                )
                return _normalize_inferred_type(io_type)
        except Exception:
            pass
    return None


def _lookup_node_output_is_list(class_type: str, slot_index: int) -> bool | None:
    """
    Determine whether `class_type`'s output `slot_index` is declared as a
    ComfyUI list output (`OUTPUT_IS_LIST[slot]` or V3 `is_output_list`).

    Returns None when unknown (including for dynamic SWF_Subworkflow wrappers
    whose _OUTPUT_IS_LIST is an unbounded unpacking sequence).
    """
    if not class_type or class_type in _SUBWORKFLOW_WRAPPER_TYPES:
        return None
    try:
        import nodes as _comfy_nodes
    except Exception:
        return None
    cls = _comfy_nodes.NODE_CLASS_MAPPINGS.get(class_type)
    if cls is None:
        return None

    out_is_list = getattr(cls, "OUTPUT_IS_LIST", None)
    if isinstance(out_is_list, (list, tuple)) and 0 <= slot_index < len(out_is_list):
        return bool(out_is_list[slot_index])

    get_schema = getattr(cls, "GET_SCHEMA", None)
    if callable(get_schema):
        try:
            schema = get_schema()
            outputs = getattr(schema, "outputs", None)
            if isinstance(outputs, (list, tuple)) and 0 <= slot_index < len(outputs):
                out_spec = outputs[slot_index]
                is_list = getattr(out_spec, "is_output_list", None)
                if is_list is not None:
                    return bool(is_list)
                if hasattr(out_spec, "as_dict"):
                    d = out_spec.as_dict()
                    if "is_output_list" in d:
                        return bool(d["is_output_list"])
        except Exception:
            pass
    return None


def _apply_widget_meta_from_spec(slot_info: dict, spec_type: str | None, spec_opts: dict):
    """
    Enrich a SubworkflowInput slot dict with UI widget metadata (`options`,
    `multiline`, `min`, `max`, `step`, and `schema_default` / `default`)
    inferred from downstream node input schemas.

    When the inner SubworkflowInput has a dynamic fallback node (`has_fallback`
    is True and `default` is None), downstream schema defaults are recorded in
    `schema_default` instead of `default` so runtime override checks do not
    confuse a downstream schema default with a static fallback literal.
    """
    slot_type = slot_info.get("type") or "*"
    if slot_type == "*" and spec_type:
        slot_info["type"] = spec_type
        slot_type = spec_type

    if not isinstance(spec_opts, dict):
        return

    has_fallback = bool(slot_info.get("has_fallback"))

    def _record_schema_default(coerced_val):
        if coerced_val is None:
            return
        if "schema_default" not in slot_info:
            slot_info["schema_default"] = coerced_val
        if not has_fallback and slot_info.get("default") is None:
            slot_info["default"] = coerced_val

    if slot_type == "COMBO" or (spec_type == "COMBO" and slot_type in ("*", "COMBO")):
        options = spec_opts.get("options")
        if isinstance(options, (list, tuple)) and options and "options" not in slot_info:
            slot_info["options"] = list(options)
        if "default" in spec_opts:
            _record_schema_default(spec_opts["default"])
        elif slot_info.get("options"):
            _record_schema_default(slot_info["options"][0])
    elif slot_type == "STRING":
        if spec_opts.get("multiline"):
            slot_info["multiline"] = True
        if "default" in spec_opts:
            _record_schema_default(_coerce_primitive_default(spec_opts["default"], "STRING"))
    elif slot_type == "BOOLEAN":
        if "default" in spec_opts:
            _record_schema_default(_coerce_primitive_default(spec_opts["default"], "BOOLEAN"))
    elif slot_type in ("INT", "FLOAT"):
        for num_key in ("min", "max", "step"):
            if num_key in spec_opts and num_key not in slot_info:
                val = spec_opts[num_key]
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    slot_info[num_key] = val
        if "default" in spec_opts:
            _record_schema_default(_coerce_primitive_default(spec_opts["default"], slot_type))


def _build_ui_scope(
    nodes_list: list[dict],
    links_list: list,
    subgraph_defs: dict,
    *,
    prefix: str = "",
    input_node_id: str | None = None,
    parent_scope: dict | None = None,
    outer_node: dict | None = None,
) -> dict:
    parsed_links = [_parse_link(lnk) for lnk in links_list]
    link_map = {lid: (src, ss) for lid, src, ss, _, _ in parsed_links}
    outgoing: dict[tuple[str, int], list[tuple[str, int, str]]] = {}
    for lid, src, ss, dst, ds in parsed_links:
        outgoing.setdefault((src, ss), []).append((dst, ds, lid))
    return {
        "nodes_list": nodes_list,
        "nodes_by_id": {str(node.get("id")): node for node in nodes_list},
        "parsed_links": parsed_links,
        "link_map": link_map,
        "outgoing": outgoing,
        "bypass_sources": _build_bypass_sources(nodes_list, link_map),
        "value_sources": _build_widget_value_sources(nodes_list, subgraph_defs),
        "subgraph_defs": subgraph_defs,
        "prefix": prefix,
        "input_node_id": input_node_id,
        "parent_scope": parent_scope,
        "outer_node": outer_node,
    }


def _scope_parent_src_for_input_slot(scope: dict, slot_idx: int) -> tuple[dict, str, int] | None:
    parent = scope.get("parent_scope")
    outer_node = scope.get("outer_node")
    if parent is None or outer_node is None:
        return None
    sg_def = scope["subgraph_defs"].get(_node_class_type(outer_node) or "")
    if not isinstance(sg_def, dict):
        return None
    sg_inputs = sg_def.get("inputs") or []
    if not (0 <= slot_idx < len(sg_inputs)):
        return None
    input_name = sg_inputs[slot_idx].get("name")
    for outer_inp in outer_node.get("inputs") or []:
        if outer_inp.get("name") == input_name and outer_inp.get("link") is not None:
            src = parent["link_map"].get(str(outer_inp["link"]))
            if src is not None:
                return parent, str(src[0]), int(src[1])
    return None


def _extract_ui_input_default_and_fallback_node(
    node_id: str,
    scope: dict,
    slot_type: str,
) -> tuple[object, dict | None]:
    """
    Try to extract a literal default value for a SubworkflowInput node from its
    fallback connection (following bypassed nodes and crossing subgraph input
    boundaries if needed). Returns `(coerced_default, fallback_source_node)`.
    """
    node = scope["nodes_by_id"].get(str(node_id))
    if not node:
        return None, None
    value_link = None
    for inp in node.get("inputs") or []:
        if inp.get("name") == "value" and inp.get("link") is not None:
            value_link = inp["link"]
            break
    if value_link is None:
        return None, None
    src = scope["link_map"].get(str(value_link))
    if src is None:
        return None, None

    cur_scope = scope
    src_node_id, src_slot = str(src[0]), int(src[1])
    seen: set[tuple[str, str, int]] = set()
    while True:
        key = (cur_scope["prefix"], src_node_id, src_slot)
        if key in seen:
            return None, None
        seen.add(key)

        if cur_scope["input_node_id"] is not None and src_node_id == cur_scope["input_node_id"]:
            parent_hop = _scope_parent_src_for_input_slot(cur_scope, src_slot)
            if parent_hop is None:
                return None, None
            cur_scope, src_node_id, src_slot = parent_hop
            continue

        if src_node_id in cur_scope["bypass_sources"]:
            next_src = cur_scope["bypass_sources"][src_node_id].get(src_slot)
            if next_src is None:
                return None, None
            src_node_id, src_slot = str(next_src[0]), int(next_src[1])
            continue
        break

    src_node = cur_scope["nodes_by_id"].get(src_node_id)
    if src_node and _is_muted_node(src_node):
        return None, None

    raw = None
    if src_node_id in cur_scope["value_sources"]:
        raw = cur_scope["value_sources"][src_node_id].get(src_slot)
    elif src_node is not None:
        raw = _extract_core_primitive_node_value(src_node)
    return _coerce_primitive_default(raw, slot_type), src_node


def _extract_ui_input_default(
    node_id: str,
    nodes_by_id: dict,
    link_map: dict,
    value_sources: dict,
    slot_type: str,
    bypass_sources: dict | None = None,
):
    """Backwards-compatible wrapper for extracting a UI input literal default."""
    scope = {
        "nodes_by_id": nodes_by_id,
        "link_map": link_map,
        "value_sources": value_sources,
        "bypass_sources": bypass_sources or {},
        "subgraph_defs": {},
        "prefix": "",
        "input_node_id": None,
        "parent_scope": None,
        "outer_node": None,
    }
    default_val, _ = _extract_ui_input_default_and_fallback_node(node_id, scope, slot_type)
    return default_val


def _collect_ui_downstream_input_specs(
    node_id: str,
    scope: dict,
    _seen: set | None = None,
) -> list[tuple[str | None, dict]]:
    """
    Inspect nodes directly fed by a UI SubworkflowInput's output slot (following
    bypassed nodes and entering native subgraph instances) to recover concrete
    types and widget options (`options`, `multiline`, `min`, `max`, `step`).
    """
    if _seen is None:
        _seen = set()
    key = (scope["prefix"], str(node_id))
    if key in _seen:
        return []
    _seen.add(key)

    specs: list[tuple[str | None, dict]] = []
    for dst_id, dst_slot, _ in scope["outgoing"].get((str(node_id), 0), []):
        dst_node = scope["nodes_by_id"].get(dst_id)
        if not dst_node or _is_muted_node(dst_node):
            continue
        if _is_bypassed_node(dst_node):
            specs.extend(_collect_ui_downstream_input_specs(dst_id, scope, _seen))
            continue

        dst_inputs = dst_node.get("inputs") or []
        dst_input_def = dst_inputs[dst_slot] if 0 <= dst_slot < len(dst_inputs) else None
        dst_input_name = dst_input_def.get("name") if isinstance(dst_input_def, dict) else None
        ct = _node_class_type(dst_node)
        if not ct:
            continue

        if ct in _BOUNDARY_NODE_TYPES:
            continue

        if ct in scope["subgraph_defs"] and dst_input_name:
            sg_def = scope["subgraph_defs"][ct]
            sg_inputs = sg_def.get("inputs") or []
            sg_slot = next((i for i, item in enumerate(sg_inputs) if item.get("name") == dst_input_name), None)
            if sg_slot is not None:
                sg_input_node_id = str((sg_def.get("inputNode") or {}).get("id", -10))
                child_prefix = f"{scope['prefix']}:{dst_id}" if scope["prefix"] else dst_id
                child_scope = _build_ui_scope(
                    sg_def.get("nodes") or [],
                    sg_def.get("links") or [],
                    scope["subgraph_defs"],
                    prefix=child_prefix,
                    input_node_id=sg_input_node_id,
                    parent_scope=scope,
                    outer_node=dst_node,
                )
                for inner_dst_id, inner_dst_slot, _ in child_scope["outgoing"].get((sg_input_node_id, sg_slot), []):
                    inner_node = child_scope["nodes_by_id"].get(inner_dst_id)
                    if not inner_node or _is_muted_node(inner_node):
                        continue
                    inner_inputs = inner_node.get("inputs") or []
                    inner_inp = inner_inputs[inner_dst_slot] if 0 <= inner_dst_slot < len(inner_inputs) else None
                    inner_name = inner_inp.get("name") if isinstance(inner_inp, dict) else None
                    inner_ct = _node_class_type(inner_node)
                    if inner_ct and inner_name:
                        st, sopts = _lookup_node_input_spec(inner_ct, inner_name)
                        if st or sopts:
                            specs.append((st, sopts))
            continue

        if dst_input_name:
            st, sopts = _lookup_node_input_spec(ct, dst_input_name)
            if st or sopts:
                specs.append((st, sopts))
    return specs


def _socket_has_grid_shape(socket_def: dict | None) -> bool:
    return isinstance(socket_def, dict) and socket_def.get("shape") == _LITEGRAPH_GRID_SHAPE


def _infer_ui_output_is_list(
    boundary_node: dict,
    scope: dict,
    _seen: set | None = None,
) -> bool:
    """
    Determine whether a UI SubworkflowOutput / SubworkflowModifier receives a
    ComfyUI list (`is_output_list=True` / `OUTPUT_IS_LIST` / LiteGraph grid shape).
    """
    # Check saved LiteGraph socket shape directly on the boundary node first.
    outputs = boundary_node.get("outputs") or []
    if outputs and _socket_has_grid_shape(outputs[0]):
        return True
    value_link = None
    for inp in boundary_node.get("inputs") or []:
        if inp.get("name") == "value":
            if _socket_has_grid_shape(inp):
                return True
            value_link = inp.get("link")
            break
    if value_link is None:
        return False

    src = scope["link_map"].get(str(value_link))
    if src is None:
        return False
    return _trace_ui_source_is_list(str(src[0]), int(src[1]), scope, _seen)


def _trace_ui_source_is_list(
    src_node_id: str,
    src_slot: int,
    scope: dict,
    _seen: set | None = None,
) -> bool:
    if _seen is None:
        _seen = set()
    key = (scope["prefix"], str(src_node_id), int(src_slot))
    if key in _seen:
        return False
    _seen.add(key)

    if scope["input_node_id"] is not None and str(src_node_id) == scope["input_node_id"]:
        parent_hop = _scope_parent_src_for_input_slot(scope, int(src_slot))
        if parent_hop is None:
            return False
        parent_scope, p_nid, p_slot = parent_hop
        return _trace_ui_source_is_list(p_nid, p_slot, parent_scope, _seen)

    if str(src_node_id) in scope["bypass_sources"]:
        next_src = scope["bypass_sources"][str(src_node_id)].get(int(src_slot))
        if next_src is None:
            return False
        return _trace_ui_source_is_list(str(next_src[0]), int(next_src[1]), scope, _seen)

    src_node = scope["nodes_by_id"].get(str(src_node_id))
    if not src_node or _is_muted_node(src_node):
        return False

    src_outputs = src_node.get("outputs") or []
    if 0 <= src_slot < len(src_outputs) and _socket_has_grid_shape(src_outputs[src_slot]):
        return True

    ct = _node_class_type(src_node)
    if not ct:
        return False

    if ct in _BOUNDARY_NODE_TYPES:
        return _infer_ui_output_is_list(src_node, scope, _seen)

    if ct in scope["subgraph_defs"]:
        sg_def = scope["subgraph_defs"][ct]
        sg_outputs = sg_def.get("outputs") or []
        if 0 <= src_slot < len(sg_outputs):
            link_ids = sg_outputs[src_slot].get("linkIds") or []
            if link_ids:
                sg_input_node_id = str((sg_def.get("inputNode") or {}).get("id", -10))
                child_prefix = f"{scope['prefix']}:{src_node_id}" if scope["prefix"] else str(src_node_id)
                child_scope = _build_ui_scope(
                    sg_def.get("nodes") or [],
                    sg_def.get("links") or [],
                    scope["subgraph_defs"],
                    prefix=child_prefix,
                    input_node_id=sg_input_node_id,
                    parent_scope=scope,
                    outer_node=src_node,
                )
                inner_src = child_scope["link_map"].get(str(link_ids[0]))
                if inner_src is not None:
                    return _trace_ui_source_is_list(str(inner_src[0]), int(inner_src[1]), child_scope, _seen)
        return False

    inferred = _lookup_node_output_is_list(ct, int(src_slot))
    return bool(inferred) if inferred is not None else False


def _discover_scope_io_ui(
    scope: dict,
    inputs: list[dict],
    outputs: list[dict],
    modifiers: list[dict],
    active_sg_ids: frozenset[str],
):
    prefix = scope["prefix"]
    for node in scope["nodes_list"]:
        if _is_muted_node(node):
            continue
        ntype = _node_class_type(node)
        local_nid = str(node.get("id"))
        full_nid = f"{prefix}:{local_nid}" if prefix else local_nid

        # Recurse into non-bypassed native subgraphs so boundary nodes inside
        # subgraphs are discovered and exposed on the outer Subworkflow node.
        if ntype and ntype in scope["subgraph_defs"] and not _is_bypassed_node(node):
            if ntype in active_sg_ids:
                continue
            sg_def = scope["subgraph_defs"][ntype]
            sg_input_node_id = str((sg_def.get("inputNode") or {}).get("id", -10))
            child_scope = _build_ui_scope(
                sg_def.get("nodes") or [],
                sg_def.get("links") or [],
                scope["subgraph_defs"],
                prefix=full_nid,
                input_node_id=sg_input_node_id,
                parent_scope=scope,
                outer_node=node,
            )
            _discover_scope_io_ui(
                child_scope,
                inputs,
                outputs,
                modifiers,
                active_sg_ids | {ntype},
            )
            continue

        if ntype == SWF_SUBWORKFLOW_INPUT:
            slot_name = _boundary_slot_name(node, full_nid)
            slot_order = _boundary_slot_order(node)
            slot_type = _boundary_output_type(node)
            default, fallback_node = _extract_ui_input_default_and_fallback_node(local_nid, scope, slot_type)
            has_fallback = fallback_node is not None
            entry = {
                "node_id": full_nid,
                "slot_name": slot_name,
                "type": slot_type,
                "order": slot_order,
                "default": default,
                "has_fallback": has_fallback,
            }
            if fallback_node is not None and _node_class_type(fallback_node) == "PrimitiveStringMultiline":
                entry["multiline"] = True
            for spec_type, spec_opts in _collect_ui_downstream_input_specs(local_nid, scope):
                _apply_widget_meta_from_spec(entry, spec_type, spec_opts)
            if entry.get("default") is None and entry["type"] != slot_type:
                re_default, _ = _extract_ui_input_default_and_fallback_node(local_nid, scope, entry["type"])
                if re_default is not None:
                    entry["default"] = re_default
            log.debug(
                "[Subworkflow] found UI input boundary node=%s slot=%r type=%s order=%d default=%r",
                full_nid,
                slot_name,
                entry["type"],
                slot_order,
                entry.get("default"),
            )
            inputs.append(entry)
        elif ntype == SWF_SUBWORKFLOW_MODIFIER:
            slot_name = _boundary_slot_name(node, full_nid)
            slot_order = _boundary_slot_order(node)
            slot_type = _boundary_output_type(node) or _boundary_value_input_type(node)
            is_list = _infer_ui_output_is_list(node, scope)
            log.debug(
                "[Subworkflow] found UI modifier boundary node=%s slot=%r type=%s order=%d is_output_list=%s",
                full_nid,
                slot_name,
                slot_type,
                slot_order,
                is_list,
            )
            modifier_info = {
                "node_id": full_nid,
                "slot_name": slot_name,
                "type": slot_type,
                "order": slot_order,
                "is_output_list": is_list,
            }
            inputs.append({
                "node_id": full_nid,
                "slot_name": slot_name,
                "type": slot_type,
                "order": slot_order,
            })
            outputs.append(modifier_info)
            modifiers.append({
                "slot_name": slot_name,
                "type": slot_type,
                "order": slot_order,
                "input_node_id": full_nid,
                "output_node_id": full_nid,
                "is_output_list": is_list,
            })
        elif ntype == SWF_SUBWORKFLOW_OUTPUT:
            slot_name = _boundary_slot_name(node, full_nid)
            slot_order = _boundary_slot_order(node)
            slot_type = _boundary_output_type(node) or _boundary_value_input_type(node)
            is_list = _infer_ui_output_is_list(node, scope)
            log.debug(
                "[Subworkflow] found UI output boundary node=%s slot=%r type=%s order=%d is_output_list=%s",
                full_nid,
                slot_name,
                slot_type,
                slot_order,
                is_list,
            )
            outputs.append({
                "node_id": full_nid,
                "slot_name": slot_name,
                "type": slot_type,
                "order": slot_order,
                "is_output_list": is_list,
            })


def _discover_workflow_io_ui(data: dict) -> tuple[list[dict], list[dict], list[dict]]:
    nodes_list = data.get("nodes", [])
    subgraph_defs = _build_subgraph_defs(data)
    root_scope = _build_ui_scope(nodes_list, data.get("links", []), subgraph_defs)

    inputs, outputs, modifiers = [], [], []
    _discover_scope_io_ui(root_scope, inputs, outputs, modifiers, frozenset())

    inputs.sort(key=_slot_sort_key)
    outputs.sort(key=_slot_sort_key)
    modifiers.sort(key=lambda x: (_slot_sort_key(x, "output_node_id"), x["slot_name"]))
    return inputs, outputs, modifiers


def _infer_api_downstream_specs(boundary_nid: str, data: dict) -> list[tuple[str | None, dict]]:
    specs: list[tuple[str | None, dict]] = []
    for nid, node in data.items():
        if str(nid).startswith("_") or not isinstance(node, dict):
            continue
        ct = node.get("class_type", "")
        if ct in _BOUNDARY_NODE_TYPES:
            continue
        for inp_name, inp_val in (node.get("inputs") or {}).items():
            if _is_api_link(inp_val) and str(inp_val[0]) == str(boundary_nid):
                st, sopts = _lookup_node_input_spec(ct, inp_name)
                if st or sopts:
                    specs.append((st, sopts))
    return specs


def _infer_api_downstream_type(boundary_nid: str, data: dict) -> str | None:
    for st, _ in _infer_api_downstream_specs(boundary_nid, data):
        if st:
            return st
    return None


def _infer_api_upstream_type(link_val, data: dict, _seen: set | None = None) -> str | None:
    if not _is_api_link(link_val):
        return None
    src_id, src_slot = str(link_val[0]), int(link_val[1])
    if _seen is None:
        _seen = set()
    if src_id in _seen:
        return None
    _seen.add(src_id)
    src_node = data.get(src_id)
    if not isinstance(src_node, dict):
        return None
    ct = src_node.get("class_type", "")
    if ct in _BOUNDARY_NODE_TYPES:
        inner_val = (src_node.get("inputs") or {}).get("value")
        return _infer_api_upstream_type(inner_val, data, _seen)
    return _lookup_node_output_type(ct, src_slot)


def _infer_api_output_is_list(link_val, data: dict, _seen: set | None = None) -> bool:
    if not _is_api_link(link_val):
        return False
    src_id, src_slot = str(link_val[0]), int(link_val[1])
    if _seen is None:
        _seen = set()
    if src_id in _seen:
        return False
    _seen.add(src_id)
    src_node = data.get(src_id)
    if not isinstance(src_node, dict):
        return False
    ct = src_node.get("class_type", "")
    if ct in _BOUNDARY_NODE_TYPES:
        inner_val = (src_node.get("inputs") or {}).get("value")
        return _infer_api_output_is_list(inner_val, data, _seen)
    inferred = _lookup_node_output_is_list(ct, src_slot)
    return bool(inferred) if inferred is not None else False


def _infer_python_literal_type(value) -> str | None:
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "INT"
    if isinstance(value, float):
        return "FLOAT"
    if isinstance(value, str):
        return "STRING"
    return None


def _api_slot_order(node_inputs: dict) -> int:
    raw = node_inputs.get("order", 0)
    if isinstance(raw, bool):
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _discover_workflow_io_api(data: dict) -> tuple[list[dict], list[dict], list[dict]]:
    inputs, outputs, modifiers = [], [], []
    for nid, node in data.items():
        if str(nid).startswith("_") or not isinstance(node, dict):
            continue
        ct = node.get("class_type", "")
        node_inputs = node.get("inputs") or {}
        slot = node_inputs.get("slot_name", nid)
        slot_order = _api_slot_order(node_inputs)
        if ct == SWF_SUBWORKFLOW_INPUT:
            value_input = node_inputs.get("value")
            has_fallback = value_input is not None
            default = None if _is_api_link(value_input) else value_input
            downstream_specs = _infer_api_downstream_specs(str(nid), data)
            slot_type = (
                next((st for st, _ in downstream_specs if st), None)
                or _infer_api_upstream_type(value_input, data)
                or _infer_python_literal_type(default)
                or "*"
            )
            entry = {
                "node_id": str(nid),
                "slot_name": slot,
                "type": slot_type,
                "order": slot_order,
                "default": default,
                "has_fallback": has_fallback,
            }
            for st, sopts in downstream_specs:
                _apply_widget_meta_from_spec(entry, st, sopts)
            log.debug(
                "[Subworkflow] found API input boundary node=%s slot=%r type=%s order=%d default=%r",
                nid,
                slot,
                entry["type"],
                slot_order,
                entry.get("default"),
            )
            inputs.append(entry)
        elif ct == SWF_SUBWORKFLOW_MODIFIER:
            value_input = node_inputs.get("value")
            slot_type = (
                _infer_api_upstream_type(value_input, data)
                or _infer_api_downstream_type(str(nid), data)
                or "*"
            )
            is_list = _infer_api_output_is_list(value_input, data)
            log.debug(
                "[Subworkflow] found API modifier boundary node=%s slot=%r type=%s order=%d is_output_list=%s",
                nid,
                slot,
                slot_type,
                slot_order,
                is_list,
            )
            inputs.append({
                "node_id": str(nid),
                "slot_name": slot,
                "type": slot_type,
                "order": slot_order,
            })
            outputs.append({
                "node_id": str(nid),
                "slot_name": slot,
                "type": slot_type,
                "order": slot_order,
                "is_output_list": is_list,
            })
            modifiers.append({
                "slot_name": slot,
                "type": slot_type,
                "order": slot_order,
                "input_node_id": str(nid),
                "output_node_id": str(nid),
                "is_output_list": is_list,
            })
        elif ct == SWF_SUBWORKFLOW_OUTPUT:
            value_input = node_inputs.get("value")
            slot_type = (
                _infer_api_upstream_type(value_input, data)
                or _infer_api_downstream_type(str(nid), data)
                or "*"
            )
            is_list = _infer_api_output_is_list(value_input, data)
            log.debug(
                "[Subworkflow] found API output boundary node=%s slot=%r type=%s order=%d is_output_list=%s",
                nid,
                slot,
                slot_type,
                slot_order,
                is_list,
            )
            outputs.append({
                "node_id": str(nid),
                "slot_name": slot,
                "type": slot_type,
                "order": slot_order,
                "is_output_list": is_list,
            })
    inputs.sort(key=_slot_sort_key)
    outputs.sort(key=_slot_sort_key)
    modifiers.sort(key=lambda x: (_slot_sort_key(x, "output_node_id"), x["slot_name"]))
    return inputs, outputs, modifiers


# ---------------------------------------------------------------------------
# Widget value resolution (UI format only)
# ---------------------------------------------------------------------------

def _node_class_type(node: dict) -> str | None:
    """
    Resolve the ComfyUI class type for a UI-format node.

    In standard LiteGraph format the class type lives in node["type"].
    In newer ComfyUI builds the type field holds a UUID.  For regular nodes
    the real class name is in node["properties"]["Node name for S&R"].
    For group nodes the UUID itself IS the registered class key in
    NODE_CLASS_MAPPINGS, so we fall back to the UUID when the property is absent.
    """
    ct = node.get("type")
    if not ct:
        return None
    if not _UUID_RE.match(str(ct)):
        return ct  # plain class name, use as-is
    # UUID: prefer the human-readable S&R name, fall back to UUID (group nodes)
    return (node.get("properties") or {}).get("Node name for S&R") or ct


def _parse_link(lnk) -> tuple[str, str, int, str, int]:
    """
    Normalise a link entry to (link_id, src_node_id, src_slot, dst_node_id, dst_slot).
    Handles both the classic array format [id, src, src_slot, dst, dst_slot, type]
    and the newer object format {"id":..., "origin_id":..., "origin_slot":..., ...}.
    """
    if isinstance(lnk, dict):
        return (
            str(lnk.get("id", "")),
            str(lnk.get("origin_id", "")),
            int(lnk.get("origin_slot", 0)),
            str(lnk.get("target_id", "")),
            int(lnk.get("target_slot", 0)),
        )
    return (str(lnk[0]), str(lnk[1]), int(lnk[2]), str(lnk[3]), int(lnk[4]))


def _is_muted_node(node: dict) -> bool:
    return node.get("mode") == 2


def _is_bypassed_node(node: dict) -> bool:
    return node.get("mode") == 4


def _node_has_linked_inputs(node: dict) -> bool:
    return any(inp.get("link") is not None for inp in (node.get("inputs") or []))


def _output_has_links(output: dict) -> bool:
    links = output.get("links")
    if isinstance(links, list):
        return len(links) > 0
    return links is not None


def _node_has_linked_outputs(node: dict) -> bool:
    return any(_output_has_links(out) for out in (node.get("outputs") or []))


def _is_ui_widget_value_node(node: dict, class_type: str | None, subgraph_defs: dict | None = None) -> bool:
    """
    Return True for non-executable UI helper nodes that act as a literal widget source.

    These are safe to fold into values only when they have no backend class, no linked
    inputs, and exactly one widget-backed output.
    """
    if not class_type:
        return False
    if subgraph_defs and class_type in subgraph_defs:
        return False

    import nodes as _comfy_nodes

    if class_type in _comfy_nodes.NODE_CLASS_MAPPINGS:
        return False
    if _node_has_linked_inputs(node):
        return False

    outputs = node.get("outputs") or []
    widgets_values = node.get("widgets_values")
    if len(outputs) != 1 or not isinstance(widgets_values, list) or not widgets_values:
        return False

    widget = outputs[0].get("widget") if isinstance(outputs[0], dict) else None
    return isinstance(widget, dict) and bool(widget.get("name"))


def _is_ui_decoration_node(node: dict, class_type: str | None, subgraph_defs: dict | None = None) -> bool:
    """
    Return True for non-executable UI-only nodes that have no runtime participation.
    """
    if not class_type:
        return False
    if subgraph_defs and class_type in subgraph_defs:
        return False

    import nodes as _comfy_nodes

    if class_type in _comfy_nodes.NODE_CLASS_MAPPINGS:
        return False
    if _is_ui_widget_value_node(node, class_type, subgraph_defs):
        return False

    return not _node_has_linked_inputs(node) and not _node_has_linked_outputs(node)


def _is_ui_virtual_node(node: dict, class_type: str | None, subgraph_defs: dict | None = None) -> bool:
    return _is_ui_decoration_node(node, class_type, subgraph_defs) or _is_ui_widget_value_node(
        node,
        class_type,
        subgraph_defs,
    )


def _build_widget_value_sources(
    nodes_list: list[dict],
    subgraph_defs: dict | None = None,
) -> dict[str, dict[int, object]]:
    """
    Return {node_id: {output_slot: literal_value}} for UI-only nodes whose outputs
    should be treated as widget literals during expansion.
    """
    value_sources: dict[str, dict[int, object]] = {}
    for node in nodes_list:
        if _is_muted_node(node):
            continue
        node_id = str(node.get("id"))
        class_type = _node_class_type(node)
        if not _is_ui_widget_value_node(node, class_type, subgraph_defs):
            continue

        widgets_values = node.get("widgets_values")
        output_values = {0: widgets_values[0]}

        if output_values:
            value_sources[node_id] = output_values
            log.debug(
                "[Subworkflow] widget value node %s (%s) output mapping=%s",
                node_id,
                class_type,
                output_values,
            )
    return value_sources


def _build_bypass_sources(nodes_list: list[dict], link_map: dict) -> dict[str, dict[int, tuple[str, int]]]:
    """
    Return {bypassed_node_id: {output_slot: (source_node_id, source_slot)}}.

    ComfyUI UI-format workflows keep bypassed nodes in the saved graph with
    mode=4, but normal prompt conversion rewires around them.  GraphBuilder
    expansion needs to perform the same rewrite explicitly.
    """
    bypass_sources: dict[str, dict[int, tuple[str, int]]] = {}
    for node in nodes_list:
        if not _is_bypassed_node(node):
            continue

        node_id = str(node.get("id"))
        inputs = node.get("inputs") or []
        outputs = node.get("outputs") or []
        linked_inputs = []
        for index, inp in enumerate(inputs):
            link_id = inp.get("link")
            if link_id is None:
                continue
            src = link_map.get(str(link_id))
            if src is not None:
                linked_inputs.append((index, inp.get("type"), src))

        output_sources: dict[int, tuple[str, int]] = {}
        for output_index, out in enumerate(outputs):
            output_type = out.get("type")
            selected = None

            for input_index, input_type, src in linked_inputs:
                if input_index == output_index and (
                    input_type == output_type or input_type == "*" or output_type == "*"
                ):
                    selected = src
                    break
            if selected is None:
                for _, input_type, src in linked_inputs:
                    if input_type == output_type or input_type == "*" or output_type == "*":
                        selected = src
                        break
            if selected is None:
                for input_index, _, src in linked_inputs:
                    if input_index == output_index:
                        selected = src
                        break
            if selected is None and linked_inputs:
                selected = linked_inputs[0][2]

            if selected is not None:
                output_sources[output_index] = selected

        bypass_sources[node_id] = output_sources
        log.debug(
            "[Subworkflow] bypass node %s (%s) output mapping=%s",
            node_id,
            _node_class_type(node),
            output_sources,
        )
    return bypass_sources


def _unpack_type_def(type_def) -> tuple[object, dict] | None:
    if not isinstance(type_def, (list, tuple)) or not type_def:
        return None
    input_type = type_def[0]
    opts = type_def[1] if len(type_def) > 1 and isinstance(type_def[1], dict) else {}
    return input_type, opts


def _has_control_after_generate(opts: dict) -> bool:
    val = opts.get("control_after_generate")
    if val is None or val is False:
        return False
    if isinstance(val, str):
        return val.strip().lower() not in {"", "false", "none", "off", "disable", "disabled"}
    return bool(val)


def _is_control_after_generate_value(widgets_values: list, index: int) -> bool:
    if index < 0 or index >= len(widgets_values):
        return False
    val = widgets_values[index]
    return isinstance(val, str) and val.lower() in _CONTROL_AFTER_GENERATE_VALUES


def _resolve_widget_input_type(input_type, opts: dict):
    """
    Return the normalized widget type if a schema input definition produces a
    UI widget, or None if it is socket-only.
    """
    if opts.get("forceInput"):
        return None
    if isinstance(input_type, list):
        return input_type
    if input_type in _V3_WIDGET_TYPES:
        return input_type
    # V3 MultiType inputs with a widget override appear as comma-separated types
    # (e.g. "STRING,IMAGE") accompanied by the override's widget options.
    if isinstance(input_type, str) and "," in input_type:
        if _WIDGET_OPT_KEYS & set(opts.keys()):
            for part in (p.strip() for p in input_type.split(",")):
                if part in _V3_WIDGET_TYPES:
                    return part
    return None


def _dynamic_combo_option_key(option):
    if isinstance(option, dict):
        if "key" in option:
            return option["key"]
        if "value" in option:
            return option["value"]
        return None
    if hasattr(option, "key"):
        return option.key
    if hasattr(option, "value"):
        return option.value
    return None


def _dynamic_combo_option_inputs(option) -> dict:
    raw = option.get("inputs") if isinstance(option, dict) else getattr(option, "inputs", None)
    if isinstance(raw, dict):
        if "required" in raw or "optional" in raw:
            return raw
        return {"required": raw}
    if isinstance(raw, list):
        required = {}
        optional = {}
        for item in raw:
            if hasattr(item, "id") and hasattr(item, "as_dict"):
                as_dict = item.as_dict()
                target = optional if getattr(item, "optional", False) else required
                io_type = getattr(item, "io_type", None) or as_dict.get("type")
                target[item.id] = (io_type, as_dict)
        return {"required": required, "optional": optional}
    return {}


def _select_dynamic_combo_option(options: list, selected_value, default_value=None):
    if not isinstance(options, list) or not options:
        return None
    candidates = [selected_value] if selected_value is not None else []
    if default_value is not None and default_value not in candidates:
        candidates.append(default_value)

    for target in candidates:
        for opt in options:
            if _dynamic_combo_option_key(opt) == target:
                return opt
        target_str = str(target)
        for opt in options:
            key = _dynamic_combo_option_key(opt)
            if key is not None and str(key) == target_str:
                return opt
        target_lower = target_str.lower()
        for opt in options:
            key = _dynamic_combo_option_key(opt)
            if key is not None and str(key).lower() == target_lower:
                return opt

    return options[0] if selected_value is None else None


def _autogrow_template_type_def(opts: dict):
    template = opts.get("template")
    if not isinstance(template, dict):
        return None
    raw_input = template.get("input")
    if isinstance(raw_input, (list, tuple)):
        return _unpack_type_def(raw_input)
    if isinstance(raw_input, dict):
        for value in raw_input.values():
            unpacked = _unpack_type_def(value)
            if unpacked is not None:
                return unpacked
    return None


def _autogrow_slot_names(
    full_name: str,
    opts: dict,
    widgets_values=None,
    node_inputs: list | None = None,
) -> list[str]:
    prefix = f"{full_name}."
    names: list[str] = []

    if node_inputs:
        for inp in node_inputs:
            inp_name = inp.get("name") or (inp.get("widget") or {}).get("name")
            if isinstance(inp_name, str) and inp_name.startswith(prefix):
                if isinstance(inp.get("widget"), dict) and inp["widget"].get("name"):
                    if inp_name not in names:
                        names.append(inp_name)
        if names:
            return names

    if isinstance(widgets_values, dict):
        for key in widgets_values:
            if isinstance(key, str) and key.startswith(prefix) and key not in names:
                names.append(key)
        if names:
            return names

    template = opts.get("template")
    if isinstance(template, dict):
        tmpl_names = template.get("names")
        if isinstance(tmpl_names, list) and tmpl_names:
            min_count = int(template.get("min", len(tmpl_names)))
            return [f"{prefix}{n}" for n in tmpl_names[:min_count]]
        tmpl_prefix = template.get("prefix")
        if isinstance(tmpl_prefix, str):
            min_count = int(template.get("min", 1))
            return [f"{prefix}{tmpl_prefix}{i}" for i in range(min_count)]
    return []


def _collect_widget_specs_from_input_types(
    input_types: dict,
    linked_names: set,
    widgets_values=None,
    node_inputs: list | None = None,
    prefix: str = "",
    state: dict | None = None,
) -> list[dict]:
    if state is None:
        state = {"index": 0}
    specs: list[dict] = []

    for category in ("required", "optional"):
        cat_inputs = input_types.get(category)
        if not isinstance(cat_inputs, dict):
            continue
        for raw_name, type_def in cat_inputs.items():
            unpacked = _unpack_type_def(type_def)
            if unpacked is None:
                continue
            input_type, opts = unpacked
            full_name = f"{prefix}.{raw_name}" if prefix else raw_name

            if input_type == _V3_AUTOGROW_TYPE:
                tmpl_unpacked = _autogrow_template_type_def(opts)
                if tmpl_unpacked is None:
                    continue
                tmpl_type, tmpl_opts = tmpl_unpacked
                resolved_tmpl = _resolve_widget_input_type(tmpl_type, tmpl_opts)
                if resolved_tmpl is None:
                    continue
                for slot_name in _autogrow_slot_names(full_name, opts, widgets_values, node_inputs):
                    idx = state["index"]
                    has_ctrl = _has_control_after_generate(tmpl_opts)
                    if isinstance(widgets_values, list) and has_ctrl:
                        if idx + 1 < len(widgets_values) and not _is_control_after_generate_value(
                            widgets_values, idx + 1
                        ):
                            has_ctrl = False
                    control_index = idx + 1 if has_ctrl else None
                    specs.append({
                        "name": slot_name,
                        "input_type": resolved_tmpl,
                        "opts": tmpl_opts,
                        "index": idx,
                        "skip": slot_name in linked_names,
                        "control_index": control_index,
                    })
                    state["index"] += 2 if control_index is not None else 1
                continue

            resolved_type = _resolve_widget_input_type(input_type, opts)
            if resolved_type is None:
                continue

            idx = state["index"]
            has_ctrl = _has_control_after_generate(opts)
            if isinstance(widgets_values, list) and has_ctrl:
                if idx + 1 < len(widgets_values) and not _is_control_after_generate_value(
                    widgets_values, idx + 1
                ):
                    has_ctrl = False
            control_index = idx + 1 if has_ctrl else None

            specs.append({
                "name": full_name,
                "input_type": resolved_type,
                "opts": opts,
                "index": idx,
                "skip": full_name in linked_names,
                "control_index": control_index,
            })
            state["index"] += 2 if control_index is not None else 1

            if resolved_type == _V3_DYNAMIC_COMBO_TYPE:
                selected_value = None
                if isinstance(widgets_values, dict):
                    selected_value = widgets_values.get(full_name)
                elif isinstance(widgets_values, list) and idx < len(widgets_values):
                    selected_value = widgets_values[idx]

                selected_opt = _select_dynamic_combo_option(
                    opts.get("options") or [],
                    selected_value,
                    default_value=opts.get("default"),
                )
                if selected_opt is not None:
                    opt_inputs = _dynamic_combo_option_inputs(selected_opt)
                    if opt_inputs:
                        specs.extend(
                            _collect_widget_specs_from_input_types(
                                opt_inputs,
                                linked_names,
                                widgets_values=widgets_values,
                                node_inputs=node_inputs,
                                prefix=full_name,
                                state=state,
                            )
                        )

    return specs


def _get_node_input_types(cls) -> dict | None:
    try:
        input_types = cls.INPUT_TYPES()
        if isinstance(input_types, dict):
            return input_types
    except Exception:
        pass

    get_schema = getattr(cls, "GET_SCHEMA", None)
    if callable(get_schema):
        try:
            schema = get_schema()
            get_v1 = getattr(schema, "get_v1_info", None)
            if callable(get_v1):
                v1_info = get_v1(cls)
                if isinstance(v1_info, dict) and isinstance(v1_info.get("input"), dict):
                    return v1_info["input"]
        except Exception:
            pass
    return None


def _iter_widget_specs(
    class_type: str,
    linked_names: set,
    widgets_values=None,
    node_inputs: list | None = None,
):
    import nodes as _comfy_nodes
    cls = _comfy_nodes.NODE_CLASS_MAPPINGS.get(class_type)
    if cls is None:
        return
    input_types = _get_node_input_types(cls)
    if not input_types:
        return

    yield from _collect_widget_specs_from_input_types(
        input_types,
        linked_names,
        widgets_values=widgets_values,
        node_inputs=node_inputs,
    )


def _widget_input_type(input_def: dict) -> str | None:
    widget = input_def.get("widget")
    if not isinstance(widget, dict) or not widget.get("name"):
        return None
    input_type = input_def.get("type")
    if isinstance(input_type, list):
        return "COMBO"
    if isinstance(input_type, str) and input_type:
        return input_type
    return None


def _looks_like_control_after_generate(input_type, widgets_values: list, value_index: int) -> bool:
    if not (isinstance(input_type, list) or input_type in ("INT", "FLOAT", "COMBO")):
        return False
    return _is_control_after_generate_value(widgets_values, value_index + 1)


def _schema_total_widget_slots(specs: list[dict]) -> int:
    if not specs:
        return 0
    last = specs[-1]
    return (last["control_index"] if last["control_index"] is not None else last["index"]) + 1


def _value_matches_widget_type(value, input_type, opts: dict) -> bool:
    if value is None:
        return True
    if input_type == "BOOLEAN":
        return isinstance(value, bool)
    if input_type == "INT":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if input_type == "FLOAT":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if input_type == "STRING":
        return isinstance(value, str)
    if input_type == _V3_DYNAMIC_COMBO_TYPE:
        options = opts.get("options")
        if isinstance(options, list) and options:
            return _select_dynamic_combo_option(options, value) is not None
        return isinstance(value, (str, int, float, bool))
    if isinstance(input_type, list) or input_type == "COMBO":
        options = input_type if isinstance(input_type, list) else opts.get("options")
        if isinstance(options, list) and options:
            if value in options:
                return True
            str_val = str(value)
            return any(str(opt) == str_val for opt in options)
        return isinstance(value, (str, int, float, bool))
    return True


def _count_spec_mismatches(specs: list[dict], widgets_values: list) -> int:
    mismatches = 0
    for spec in specs:
        idx = spec["index"]
        if idx >= len(widgets_values):
            mismatches += 1
            continue
        if not _value_matches_widget_type(widgets_values[idx], spec["input_type"], spec["opts"]):
            mismatches += 1
        ctrl_idx = spec["control_index"]
        if ctrl_idx is not None and not _is_control_after_generate_value(widgets_values, ctrl_idx):
            mismatches += 1
    return mismatches


def _resolve_positional_widget_specs(
    class_type: str,
    linked_names: set,
    widgets_values: list,
    node_inputs: list | None = None,
) -> list[dict]:
    """
    Align positional widgets_values with widget names and control-after-generate
    indices, supporting both classic V1 inputs and V3 dynamic inputs
    (COMFY_DYNAMICCOMBO_V3, COMFY_AUTOGROW_V3, widget-backed MultiType, and
    socketless V3 widgets).
    """
    class_specs = list(
        _iter_widget_specs(
            class_type,
            linked_names,
            widgets_values=widgets_values,
            node_inputs=node_inputs,
        )
        or []
    )
    if not node_inputs:
        return class_specs

    schema_by_name = {spec["name"]: spec for spec in class_specs}
    dynamic_choices: dict[str, object] = {}
    saved_specs: list[dict] = []
    consumed_widget_names: list[str] = []
    widget_index = 0

    for inp in node_inputs:
        widget_name = (inp.get("widget") or {}).get("name")
        input_type = _widget_input_type(inp)
        if not widget_name or input_type is None:
            continue
        if widget_index >= len(widgets_values):
            break

        input_name = inp.get("name") or widget_name
        spec = schema_by_name.get(input_name) or schema_by_name.get(widget_name)

        if input_type == _V3_DYNAMIC_COMBO_TYPE:
            dynamic_choices[input_name] = widgets_values[widget_index]
            refreshed = list(
                _iter_widget_specs(
                    class_type,
                    linked_names,
                    widgets_values=dynamic_choices,
                    node_inputs=node_inputs,
                )
                or []
            )
            if refreshed:
                schema_by_name = {item["name"]: item for item in refreshed}
                spec = schema_by_name.get(input_name) or schema_by_name.get(widget_name)

        if spec is not None:
            has_control = _has_control_after_generate(spec["opts"]) and _is_control_after_generate_value(
                widgets_values, widget_index + 1
            )
        else:
            has_control = _looks_like_control_after_generate(input_type, widgets_values, widget_index)

        consumed_widget_names.append(input_name)
        saved_specs.append({
            "name": input_name,
            "input_type": spec["input_type"] if spec is not None else input_type,
            "opts": spec["opts"] if spec is not None else {},
            "index": widget_index,
            "skip": input_name in linked_names or widget_name in linked_names,
            "control_index": widget_index + 1 if has_control else None,
        })
        widget_index += 2 if has_control else 1

    if widget_index == 0:
        return class_specs

    class_exact = bool(class_specs) and _schema_total_widget_slots(class_specs) == len(widgets_values)

    if widget_index == len(widgets_values):
        if class_exact:
            saved_mismatches = _count_spec_mismatches(saved_specs, widgets_values)
            class_mismatches = _count_spec_mismatches(class_specs, widgets_values)
            if class_mismatches < saved_mismatches:
                log.debug(
                    "[Subworkflow] node type %s saved input order mismatches widgets_values "
                    "(%d vs %d type mismatch(es)); using V3 class schema widget order",
                    class_type,
                    saved_mismatches,
                    class_mismatches,
                )
                return class_specs
        return saved_specs

    if widget_index < len(widgets_values):
        # If saved inputs omit a socketless or dynamic V3 widget in the middle
        # of the node, prefer the full class schema expansion when its slot
        # count matches widgets_values exactly.
        if class_exact:
            class_order = {spec["name"]: i for i, spec in enumerate(class_specs)}
            consumed_positions = [class_order[n] for n in consumed_widget_names if n in class_order]
            missing_before_end = bool(consumed_positions) and any(
                spec["name"] not in consumed_widget_names
                for spec in class_specs[:max(consumed_positions)]
            )
            if missing_before_end or _count_spec_mismatches(class_specs, widgets_values) == 0:
                log.debug(
                    "[Subworkflow] node type %s has dynamic/socketless widget(s) omitted or "
                    "reordered in saved inputs; using V3 class schema widget order",
                    class_type,
                )
                return class_specs

        remaining_specs = [
            spec for spec in class_specs
            if spec["name"] not in consumed_widget_names
        ]
        applied = []
        cursor = widget_index
        for spec in remaining_specs:
            if cursor >= len(widgets_values):
                break
            has_control = _has_control_after_generate(spec["opts"]) and _is_control_after_generate_value(
                widgets_values, cursor + 1
            )
            applied.append(spec["name"])
            saved_specs.append({
                "name": spec["name"],
                "input_type": spec["input_type"],
                "opts": spec["opts"],
                "index": cursor,
                "skip": spec["skip"],
                "control_index": cursor + 1 if has_control else None,
            })
            cursor += 2 if has_control else 1

        if cursor >= len(widgets_values):
            log.debug(
                "[Subworkflow] node type %s saved input widget metadata is incomplete "
                "(mapped prefix %d/%d widget value(s), names=%s); appended missing "
                "widget names from class order=%s",
                class_type,
                widget_index,
                len(widgets_values),
                consumed_widget_names,
                applied,
            )
            return saved_specs

        log.debug(
            "[Subworkflow] node type %s saved input widget metadata is incomplete "
            "(mapped %d/%d widget value(s), names=%s); falling back to class widget order",
            class_type,
            widget_index,
            len(widgets_values),
            consumed_widget_names,
        )
        return class_specs

    return saved_specs


def _get_widget_values(
    class_type: str,
    linked_names: set,
    widgets_values,
    node_inputs: list | None = None,
    widgets_values_named: dict | None = None,
) -> dict:
    """
    Return {widget_name: value} by aligning widgets_values_named or widgets_values
    with the node's active V1/V3 widget list, including COMFY_DYNAMICCOMBO_V3
    dotted sub-inputs and control-after-generate companion widgets.
    """
    result = {}

    named_values = (
        widgets_values_named
        if isinstance(widgets_values_named, dict) and widgets_values_named
        else (widgets_values if isinstance(widgets_values, dict) else None)
    )
    if named_values is not None:
        specs = list(
            _iter_widget_specs(
                class_type,
                linked_names,
                widgets_values=named_values,
                node_inputs=node_inputs,
            )
            or []
        )
        active_names = set()
        dynamic_prefixes = set()
        for spec in specs:
            name = spec["name"]
            active_names.add(name)
            if spec["input_type"] == _V3_DYNAMIC_COMBO_TYPE:
                dynamic_prefixes.add(f"{name}.")
            if not spec["skip"] and name in named_values:
                result[name] = named_values[name]

        # Preserve any active widget-backed inputs declared in node_inputs that
        # were not covered by class specs (e.g. custom frontend widgets), while
        # excluding stale sub-inputs from unselected DynamicCombo options.
        for inp in node_inputs or []:
            widget_name = (inp.get("widget") or {}).get("name")
            if not widget_name:
                continue
            input_name = inp.get("name") or widget_name
            if input_name in result or input_name in linked_names or widget_name in linked_names:
                continue
            if input_name not in active_names and any(input_name.startswith(p) for p in dynamic_prefixes):
                continue
            if input_name in named_values:
                result[input_name] = named_values[input_name]
            elif widget_name in named_values:
                result[input_name] = named_values[widget_name]
        return result

    if not isinstance(widgets_values, list):
        log.warning(
            "[Subworkflow] node type %s has unsupported widgets_values type %s",
            class_type,
            type(widgets_values).__name__,
        )
        return result

    for spec in _resolve_positional_widget_specs(class_type, linked_names, widgets_values, node_inputs):
        index = spec["index"]
        if index >= len(widgets_values):
            break
        if not spec["skip"]:
            result[spec["name"]] = widgets_values[index]
    return result


def _next_controlled_value(value, input_type, opts: dict, mode: str):
    mode = str(mode).lower()
    if mode in ("fixed", "none", ""):
        return value

    if isinstance(input_type, list) or input_type == "COMBO":
        options = input_type if isinstance(input_type, list) else opts.get("options")
        if not isinstance(options, list) or not options:
            return value
        if mode == "randomize":
            return random.choice(options)
        try:
            idx = options.index(value)
        except ValueError:
            idx = 0
        if mode == "increment":
            return options[(idx + 1) % len(options)]
        if mode == "decrement":
            return options[(idx - 1) % len(options)]
        return value

    min_value = opts.get("min", 0)
    max_value = opts.get("max", 0xffffffffffffffff if input_type == "INT" else 1.0)
    step = opts.get("step", 1)

    if input_type == "INT":
        min_value = int(min_value)
        max_value = int(max_value)
        step = int(step) if step else 1
        value = int(value)
        if mode == "increment":
            return min_value if value + step > max_value else value + step
        if mode == "decrement":
            return max_value if value - step < min_value else value - step
        if mode == "randomize":
            return random.randint(min_value, max_value)
    elif input_type == "FLOAT":
        min_value = float(min_value)
        max_value = float(max_value)
        step = float(step) if step else 1.0
        value = float(value)
        if mode == "increment":
            return min_value if value + step > max_value else value + step
        if mode == "decrement":
            return max_value if value - step < min_value else value - step
        if mode == "randomize":
            return random.uniform(min_value, max_value)

    return value


def _nodes_have_active_control_after_generate(nodes_list: list) -> bool:
    for node in nodes_list:
        if _is_muted_node(node) or _is_bypassed_node(node):
            continue
        class_type = _node_class_type(node)
        widgets_values = node.get("widgets_values")
        if not class_type or not isinstance(widgets_values, list):
            continue

        node_inputs = node.get("inputs") or []
        linked_names = {
            inp.get("name")
            for inp in node_inputs
            if inp.get("name") and inp.get("link") is not None
        }
        for spec in _resolve_positional_widget_specs(class_type, linked_names, widgets_values, node_inputs):
            control_index = spec["control_index"]
            if control_index is None or control_index >= len(widgets_values):
                continue
            mode = str(widgets_values[control_index]).strip().lower()
            if mode not in ("fixed", "none", ""):
                return True
    return False


def workflow_has_active_control_after_generate(data: dict) -> bool:
    """
    Return True if a UI-format workflow contains at least one active (unmuted,
    unbypassed) control-after-generate widget whose mode mutates between runs.
    """
    if not isinstance(data, dict) or not is_ui_format(data):
        return False
    if _nodes_have_active_control_after_generate(data.get("nodes", [])):
        return True
    for subgraph in ((data.get("definitions") or {}).get("subgraphs") or []):
        if isinstance(subgraph, dict) and _nodes_have_active_control_after_generate(subgraph.get("nodes") or []):
            return True
    return False


def _apply_control_after_generate_to_nodes(nodes_list: list, location: str) -> tuple[int, int]:
    candidates = 0
    changed = 0
    for node in nodes_list:
        if _is_muted_node(node) or _is_bypassed_node(node):
            continue
        class_type = _node_class_type(node)
        widgets_values = node.get("widgets_values")
        if not class_type or not isinstance(widgets_values, list):
            continue

        node_inputs = node.get("inputs") or []
        linked_names = {
            inp.get("name")
            for inp in node_inputs
            if inp.get("name") and inp.get("link") is not None
        }
        named_values = node.get("widgets_values_named")
        for spec in _resolve_positional_widget_specs(class_type, linked_names, widgets_values, node_inputs):
            value_index = spec["index"]
            control_index = spec["control_index"]
            if control_index is None or control_index >= len(widgets_values):
                continue
            if value_index >= len(widgets_values):
                continue

            candidates += 1
            old_value = widgets_values[value_index]
            mode = widgets_values[control_index]
            try:
                new_value = _next_controlled_value(old_value, spec["input_type"], spec["opts"], mode)
            except (TypeError, ValueError) as e:
                log.warning(
                    "[Subworkflow] control-after-generate skipped %s node %s %s value=%r mode=%r: %s",
                    location,
                    node.get("id"),
                    spec["name"],
                    old_value,
                    mode,
                    e,
                )
                continue
            if new_value == old_value:
                continue
            widgets_values[value_index] = new_value
            if isinstance(named_values, dict) and spec["name"] in named_values:
                named_values[spec["name"]] = new_value
            changed += 1
            log.debug(
                "[Subworkflow] control-after-generate updated %s node %s %s from %r to %r (%s)",
                location,
                node.get("id"),
                spec["name"],
                old_value,
                new_value,
                mode,
            )

    return candidates, changed


def apply_control_after_generate(data: dict) -> int:
    """
    Mutate cached UI-format workflow widget values the same way ComfyUI's
    frontend advances control-after-generate widgets between queued runs.
    """
    if not is_ui_format(data):
        return 0

    candidates, changed = _apply_control_after_generate_to_nodes(data.get("nodes", []), "workflow")

    for subgraph in ((data.get("definitions") or {}).get("subgraphs") or []):
        if not isinstance(subgraph, dict):
            continue
        sg_candidates, sg_changed = _apply_control_after_generate_to_nodes(
            subgraph.get("nodes") or [],
            f"subgraph {subgraph.get('id')}",
        )
        candidates += sg_candidates
        changed += sg_changed

    if changed:
        log.debug("[Subworkflow] updated %d cached control-after-generate widget(s)", changed)
    return changed


# ---------------------------------------------------------------------------
# Subgraph expansion
# ---------------------------------------------------------------------------

def build_expansion(
    data: dict,
    outer_inputs: dict,
    runtime_inputs_info: list[dict] | None = None,
    selected_outputs_info: list[dict] | None = None,
    boundary_inputs_info: list[dict] | None = None,
    boundary_outputs_info: list[dict] | None = None,
    prune_unused: bool = True,
):
    """
    Build a GraphBuilder subgraph from an inner workflow.
    Accepts both UI format and API format.

    outer_inputs: {"swf_in_0": value, "swf_in_1": value, ...}
    Returns (output_refs, graph).
    """
    info = get_workflow_interface(data)
    runtime_inputs_info = info["inputs"] if runtime_inputs_info is None else runtime_inputs_info
    selected_outputs_info = info["outputs"] if selected_outputs_info is None else selected_outputs_info
    boundary_inputs_info = info["raw_inputs"] if boundary_inputs_info is None else boundary_inputs_info
    boundary_outputs_info = info["raw_outputs"] if boundary_outputs_info is None else boundary_outputs_info

    if is_ui_format(data):
        output_refs, graph = _build_expansion_ui(
            data,
            outer_inputs,
            runtime_inputs_info,
            selected_outputs_info,
            boundary_inputs_info,
            boundary_outputs_info,
        )
    else:
        output_refs, graph = _build_expansion_api(
            data,
            outer_inputs,
            runtime_inputs_info,
            selected_outputs_info,
            boundary_inputs_info,
            boundary_outputs_info,
        )
    wrapped_refs = _wrap_expansion_outputs(graph, output_refs)
    if prune_unused:
        _prune_dead_branches(graph, wrapped_refs)
    return wrapped_refs, graph


def _wrap_expansion_outputs(graph: GraphBuilder, output_refs: list) -> list:
    """
    Wrap each expansion output slot so ComfyUI's subgraph result resolver
    preserves list outputs without flattening items across slots.

    - Linked outputs (referencing a node in `graph`) are routed through an
      internal SWF_SubworkflowOutputCollector node (`is_input_list=True`,
      `is_output_list=False`), whose cached output is a length-1 list
      `[[item0, item1, ...]]`.
    - Direct literal / passthrough values are wrapped in a 1-element list
      `[val]` so `merge_result_data` (with `OUTPUT_IS_LIST=True`) unpacks
      them back to a single-item slot `[val]` without mistaking 2-element
      Python lists for graph links.
    """
    wrapped = []
    for idx, ref in enumerate(output_refs):
        if _is_graph_link(ref) and ref[0] in graph.nodes:
            collector_id = f"__swf_out_{idx}"
            while collector_id in graph.nodes:
                collector_id = f"_{collector_id}"
            collector = graph.node(SWF_SUBWORKFLOW_OUTPUT_COLLECTOR, id=collector_id)
            _hide_expanded_node_display(collector)
            collector.set_input("value", ref)
            wrapped.append(collector.out(0))
        else:
            wrapped.append([ref])
    return wrapped


def build_modifier_source_expansion(data: dict, outer_inputs: dict):
    info = get_workflow_interface(data)
    if not info["modifiers"]:
        raise ValueError("No Subworkflow Modifier nodes found in inner workflow.")

    selected_outputs_info = [
        item for item in info["raw_outputs"]
        if item["node_id"] in {modifier["output_node_id"] for modifier in info["modifiers"]}
    ]
    output_refs, graph = build_expansion(
        data,
        outer_inputs,
        runtime_inputs_info=[],
        selected_outputs_info=selected_outputs_info,
        boundary_inputs_info=info["raw_inputs"],
        boundary_outputs_info=info["raw_outputs"],
    )
    _prune_graph_to_output_refs(graph, output_refs)
    return output_refs, graph


def _iter_graph_link_node_ids(value):
    """Yield internal graph node IDs referenced by a possibly nested input value."""
    if _is_graph_link(value):
        yield value[0]
        return
    if isinstance(value, dict):
        values = value.values()
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        return
    for item in values:
        yield from _iter_graph_link_node_ids(item)


def _is_output_node_class(class_type: str | None) -> bool:
    if not class_type:
        return False
    try:
        import nodes as _comfy_nodes
    except Exception:
        return False
    cls = _comfy_nodes.NODE_CLASS_MAPPINGS.get(class_type)
    if cls is None:
        return False
    if getattr(cls, "OUTPUT_NODE", False):
        return True
    get_schema = getattr(cls, "GET_SCHEMA", None)
    if callable(get_schema):
        try:
            schema = get_schema()
            if getattr(schema, "is_output_node", False):
                return True
        except Exception:
            pass
    return False


def _prune_graph_to_roots(graph: GraphBuilder, root_node_ids: list[str], reason: str):
    required: set[str] = set()
    pending = list(root_node_ids)

    while pending:
        node_id = pending.pop()
        if node_id in required:
            continue
        node = graph.nodes.get(node_id)
        if node is None:
            continue
        required.add(node_id)
        for value in node.inputs.values():
            pending.extend(_iter_graph_link_node_ids(value))

    removed = set(graph.nodes) - required
    for node_id in removed:
        del graph.nodes[node_id]
    if removed:
        log.debug("[Subworkflow] pruned %d %s", len(removed), reason)


def _prune_dead_branches(graph: GraphBuilder, output_refs: list):
    """
    Prune disconnected / dead inner branches that feed neither an exposed
    Subworkflow output nor an inner OUTPUT_NODE (e.g. SaveImage / SaveVideo).
    """
    roots = list(_iter_graph_link_node_ids(output_refs))
    for nid, node in graph.nodes.items():
        if _is_output_node_class(getattr(node, "class_type", None)):
            roots.append(nid)
    _prune_graph_to_roots(graph, roots, "dead inner branch node(s) from expansion")


def _prune_graph_to_output_refs(graph: GraphBuilder, output_refs: list):
    """Keep only nodes required to produce the selected expansion outputs."""
    roots = list(_iter_graph_link_node_ids(output_refs))
    _prune_graph_to_roots(graph, roots, "unrelated node(s) from modifier source expansion")


def _is_graph_link(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and isinstance(value[1], (int, float))
    )


def _validate_outer_runtime_inputs(inputs_info: list[dict], outer_inputs: dict, workflow_format: str):
    for i, inp in enumerate(inputs_info):
        expected_type = inp.get("type") or "*"
        if expected_type in ("*", ""):
            continue

        key = f"swf_in_{i}"
        value = outer_inputs.get(key)
        if value is None or _is_graph_link(value):
            continue

        if expected_type == "VIDEO" and not hasattr(value, "get_components"):
            raise TypeError(
                f"Subworkflow input {i} '{inp.get('slot_name')}' expects VIDEO "
                f"from {workflow_format} boundary node {inp.get('node_id')}, "
                f"but received {type(value).__name__}. Connect a VIDEO output, "
                "not IMAGE frames."
            )
        if expected_type == "STRING" and not isinstance(value, str):
            raise TypeError(
                f"Subworkflow input {i} ({key}) '{inp.get('slot_name')}' expects STRING "
                f"from {workflow_format} boundary node {inp.get('node_id')}, "
                f"but received {type(value).__name__} ({value!r})."
            )


def _hide_expanded_node_display(gb_node):
    """
    Prevent UI-emitting inner nodes from attaching previews to the outer
    Subworkflow wrapper node.
    """
    gb_node.set_override_display_id(f"__swf_internal__:{gb_node.id}")


def _build_subgraph_defs(data: dict) -> dict:
    """Extract subgraph (group node) definitions from workflow data, keyed by UUID."""
    result = {}
    for sg in ((data.get("definitions") or {}).get("subgraphs") or []):
        if isinstance(sg, dict) and sg.get("id"):
            result[sg["id"]] = sg
    return result


def _format_missing_node_error(missing_nodes: list[dict], workflow_format: str) -> str:
    lines = [
        f"Inner {workflow_format} workflow uses node types that are not installed in this ComfyUI instance."
    ]
    for item in missing_nodes:
        lines.append(
            f"- node {item['node_id']}: {item['class_type']}"
            + (f" ({item['title']})" if item.get("title") else "")
        )
    lines.append("Install the missing custom node package(s) and run the subworkflow again.")
    return "\n".join(lines)


def _missing_ui_nodes(nodes_list: list[dict], subgraph_defs: dict) -> list[dict]:
    import nodes as _comfy_nodes

    missing = []
    seen = set()
    for node in nodes_list:
        if _is_muted_node(node):
            continue
        node_id = str(node.get("id"))
        class_type = _node_class_type(node)
        if not class_type:
            key = (node_id, "<unknown>")
            if key not in seen:
                seen.add(key)
                missing.append({
                    "node_id": node_id,
                    "class_type": "<unknown>",
                    "title": node.get("title"),
                })
            continue
        if _is_ui_virtual_node(node, class_type, subgraph_defs):
            continue
        if class_type in subgraph_defs or class_type in _comfy_nodes.NODE_CLASS_MAPPINGS:
            continue
        key = (node_id, class_type)
        if key in seen:
            continue
        seen.add(key)
        missing.append({
            "node_id": node_id,
            "class_type": class_type,
            "title": node.get("title"),
        })
    return missing


def _missing_api_nodes(data: dict) -> list[dict]:
    import nodes as _comfy_nodes

    missing = []
    seen = set()
    for node_id, node in data.items():
        if str(node_id).startswith("_"):
            continue
        class_type = node.get("class_type")
        if not class_type:
            key = (str(node_id), "<unknown>")
            if key not in seen:
                seen.add(key)
                missing.append({
                    "node_id": str(node_id),
                    "class_type": "<unknown>",
                    "title": node.get("_meta", {}).get("title") if isinstance(node.get("_meta"), dict) else None,
                })
            continue
        if class_type in _comfy_nodes.NODE_CLASS_MAPPINGS:
            continue
        key = (str(node_id), class_type)
        if key in seen:
            continue
        seen.add(key)
        missing.append({
            "node_id": str(node_id),
            "class_type": class_type,
            "title": node.get("_meta", {}).get("title") if isinstance(node.get("_meta"), dict) else None,
        })
    return missing


def validate_workflow_nodes_installed(data: dict):
    """
    Raise an execution-time error if the inner workflow references node types that
    are not installed in the current ComfyUI instance.
    """
    if is_ui_format(data):
        subgraph_defs = _build_subgraph_defs(data)
        missing = _missing_ui_nodes(data.get("nodes", []), subgraph_defs)
        for sg in subgraph_defs.values():
            missing.extend(_missing_ui_nodes(sg.get("nodes") or [], subgraph_defs))
        if missing:
            log.warning("[Subworkflow] UI workflow has missing node types: %s", missing)
            raise RuntimeError(_format_missing_node_error(missing, "UI"))
        return

    missing = _missing_api_nodes(data)
    if missing:
        log.warning("[Subworkflow] API workflow has missing node types: %s", missing)
        raise RuntimeError(_format_missing_node_error(missing, "API"))


def _boundary_value_src(
    node_id: str,
    nodes_by_id: dict,
    link_map: dict,
    fallback_dst_to_src: dict[str, tuple[str, int]],
) -> tuple[str, int] | None:
    """
    Resolve the incoming source `(src_node_id, src_slot)` connected specifically
    to the `value` input socket of a boundary node (SubworkflowInput,
    SubworkflowOutput, or SubworkflowModifier).

    Avoids accidentally binding to another converted input such as `slot_name`.
    """
    node = nodes_by_id.get(str(node_id))
    if isinstance(node, dict) and node.get("inputs"):
        saw_value_input = False
        for inp in node.get("inputs") or []:
            if inp.get("name") == "value":
                saw_value_input = True
                link_id = inp.get("link")
                if link_id is not None:
                    return link_map.get(str(link_id))
                return None
        if saw_value_input:
            return None
    return fallback_dst_to_src.get(str(node_id))


def _expand_subgraph(
    outer_node: dict,
    sg_def: dict,
    outer_link_map: dict,
    outer_resolve_fn,
    graph,
    id_prefix: str,
    subgraph_defs: dict | None = None,
    active_subgraph_ids: frozenset[str] | None = None,
    boundary_ctx: dict | None = None,
    boundary_prefix: str | None = None,
) -> list:
    """
    Expand a subgraph (group node) definition inline into the GraphBuilder.

    Supports nested subgraphs, muted nodes (mode=2), chained bypassed nodes
    (mode=4), UI widget-value sources, and Subworkflow Input / Output / Modifier
    boundary nodes placed inside the subgraph.

    Returns a list of NodeRefs corresponding to sg_def['outputs'].
    """
    import nodes as _comfy_nodes

    subgraph_defs = subgraph_defs or {}
    sg_id = sg_def.get("id")
    active_ids = active_subgraph_ids or frozenset()
    if sg_id:
        if sg_id in active_ids:
            raise ValueError(f"Recursive native subgraph cycle detected involving subgraph {sg_id!r}.")
        active_ids = active_ids | {sg_id}

    b_prefix = boundary_prefix if boundary_prefix is not None else id_prefix
    fi_node_ids = boundary_ctx["fi_node_ids"] if boundary_ctx else set()
    fo_node_ids = boundary_ctx["fo_node_ids"] if boundary_ctx else set()
    fi_value = boundary_ctx["fi_value"] if boundary_ctx else {}
    func_node_ids = fi_node_ids | fo_node_ids

    sg_nodes       = sg_def.get("nodes") or []
    sg_links       = sg_def.get("links") or []
    sg_inputs_def  = sg_def.get("inputs") or []
    sg_outputs_def = sg_def.get("outputs") or []
    input_node_id  = str((sg_def.get("inputNode") or {}).get("id", -10))

    # Parse inner links.
    parsed = [_parse_link(lnk) for lnk in sg_links]
    sg_link_map = {lid: (src, ss) for lid, src, ss, _, _ in parsed}
    sg_nodes_by_id = {str(node.get("id")): node for node in sg_nodes}
    sg_dst_to_src: dict[str, tuple[str, int]] = {}
    for _, src, ss, dst, _ in parsed:
        sg_dst_to_src.setdefault(dst, (src, ss))

    sg_muted_ids = {str(node.get("id")) for node in sg_nodes if _is_muted_node(node)}
    sg_bypass_sources = _build_bypass_sources(sg_nodes, sg_link_map)
    sg_value_sources = _build_widget_value_sources(sg_nodes, subgraph_defs=subgraph_defs)

    # Identify any SWF boundary nodes located directly inside this subgraph.
    sg_local_fi: dict[str, str] = {}   # local_nid -> full_boundary_id
    sg_local_fo: dict[str, str] = {}   # local_nid -> full_boundary_id
    sg_local_func: set[str] = set()
    sg_fo_src: dict[str, tuple[str, int] | None] = {}
    sg_fi_fallback_src: dict[str, tuple[str, int]] = {}

    if boundary_ctx:
        for node in sg_nodes:
            nid = str(node.get("id"))
            if nid in sg_muted_ids:
                continue
            full_id = f"{b_prefix}:{nid}" if b_prefix else nid
            if full_id in fi_node_ids:
                sg_local_fi[nid] = full_id
                sg_local_func.add(nid)
                fb = _boundary_value_src(nid, sg_nodes_by_id, sg_link_map, sg_dst_to_src)
                if fb is not None:
                    sg_fi_fallback_src[nid] = fb
            if full_id in fo_node_ids:
                sg_local_fo[nid] = full_id
                sg_local_func.add(nid)
                sg_fo_src[nid] = _boundary_value_src(nid, sg_nodes_by_id, sg_link_map, sg_dst_to_src)

    # Build outer_values_by_slot: {subgraph_input_slot_index -> resolved value}
    sg_input_name_to_slot = {inp.get("name"): i for i, inp in enumerate(sg_inputs_def)}
    outer_values_by_slot: dict[int, object] = {}
    for outer_inp in (outer_node.get("inputs") or []):
        name    = outer_inp.get("name")
        link_id = outer_inp.get("link")
        if name and link_id is not None:
            slot_idx = sg_input_name_to_slot.get(name)
            if slot_idx is not None:
                src = outer_link_map.get(str(link_id))
                if src:
                    outer_values_by_slot[slot_idx] = outer_resolve_fn(src[0], src[1])

    # Pass 1: register regular inner nodes (skip boundary, muted, bypassed, widget-value, nested subgraphs).
    sg_refs: dict = {}
    nested_subgraph_nodes: dict[str, tuple[dict, str]] = {}
    sg_subgraph_outputs: dict[str, list] = {}

    for node in sg_nodes:
        nid = str(node.get("id"))
        if nid in sg_local_func or nid in sg_muted_ids or nid in sg_bypass_sources or nid in sg_value_sources:
            continue
        ct = _node_class_type(node)
        if not ct:
            log.warning("[Subworkflow] subgraph node id=%s has no class_type, skipping", nid)
            continue
        if ct in subgraph_defs:
            nested_subgraph_nodes[nid] = (node, ct)
            continue
        if _is_ui_decoration_node(node, ct, subgraph_defs=subgraph_defs):
            continue
        if ct not in _comfy_nodes.NODE_CLASS_MAPPINGS:
            log.warning("[Subworkflow] subgraph node id=%s type=%r not in NODE_CLASS_MAPPINGS, skipping", nid, ct)
            continue
        gb_node = graph.node(ct, id=f"{id_prefix}_{nid}")
        _hide_expanded_node_display(gb_node)
        sg_refs[nid] = gb_node

    def expand_nested_subgraph(nid: str, _expanding: set[str] | None = None):
        if nid in sg_subgraph_outputs:
            return sg_subgraph_outputs[nid]
        entry = nested_subgraph_nodes.get(nid)
        if entry is None:
            return None
        if _expanding is None:
            _expanding = set()
        if nid in _expanding:
            raise ValueError(f"Cyclic nested subgraph reference at node {nid!r}.")
        _expanding.add(nid)
        sub_node, sub_ct = entry
        refs = _expand_subgraph(
            outer_node=sub_node,
            sg_def=subgraph_defs[sub_ct],
            outer_link_map=sg_link_map,
            outer_resolve_fn=lambda s_id, s_slot: resolve_sg_node_slot(s_id, s_slot),
            graph=graph,
            id_prefix=f"{id_prefix}_{nid}",
            subgraph_defs=subgraph_defs,
            active_subgraph_ids=active_ids,
            boundary_ctx=boundary_ctx,
            boundary_prefix=f"{b_prefix}:{nid}" if b_prefix else nid,
        )
        sg_subgraph_outputs[nid] = refs
        return refs

    def resolve_sg_input_boundary(local_nid: str, _seen: set | None = None):
        full_id = sg_local_fi[local_nid]
        val = fi_value.get(full_id)
        if val is not None:
            return val
        fb = sg_fi_fallback_src.get(local_nid)
        return resolve_sg_node_slot(fb[0], fb[1], _seen) if fb else None

    def resolve_sg_node_slot(src_id: str, src_slot: int, _seen: set | None = None):
        src_id = str(src_id)
        src_slot = int(src_slot)
        if _seen is None:
            _seen = set()
        key = (src_id, src_slot)
        if key in _seen:
            raise ValueError(f"Cyclic link detected inside subgraph {sg_id or id_prefix!r} at node {src_id}:{src_slot}.")
        _seen.add(key)

        if src_id in sg_muted_ids:
            log.debug("[Subworkflow] subgraph link from muted node %s slot %d ignored", src_id, src_slot)
            return None
        if src_id in sg_local_fi:
            return resolve_sg_input_boundary(src_id, _seen)
        if src_id in sg_local_fo:
            fo_src = sg_fo_src.get(src_id)
            return resolve_sg_node_slot(fo_src[0], fo_src[1], _seen) if fo_src else None
        if src_id in sg_bypass_sources:
            bypass_src = sg_bypass_sources[src_id].get(src_slot)
            if bypass_src is None:
                log.warning("[Subworkflow] subgraph bypass node %s slot %d has no source", src_id, src_slot)
                return None
            return resolve_sg_node_slot(bypass_src[0], bypass_src[1], _seen)
        if src_id in sg_value_sources:
            return sg_value_sources[src_id].get(src_slot)
        if src_id == input_node_id:
            return outer_values_by_slot.get(src_slot)
        if src_id in nested_subgraph_nodes:
            refs = expand_nested_subgraph(src_id)
            return refs[src_slot] if refs and src_slot < len(refs) else None
        ref = sg_refs.get(src_id)
        if ref is None:
            log.warning("[Subworkflow] subgraph src node %s slot %d not in sg_refs", src_id, src_slot)
            return None
        return ref.out(src_slot)

    def resolve_sg_link(link_id: str):
        src = sg_link_map.get(str(link_id))
        if src is None:
            return None
        return resolve_sg_node_slot(src[0], src[1])

    # Expand any nested subgraphs not yet triggered lazily.
    for nid in list(nested_subgraph_nodes):
        expand_nested_subgraph(nid)

    # Pass 2: wire inner nodes.
    for node in sg_nodes:
        nid     = str(node.get("id"))
        gb_node = sg_refs.get(nid)
        if gb_node is None:
            continue
        ct             = _node_class_type(node)
        node_inputs    = node.get("inputs") or []
        widgets_values = node.get("widgets_values") or []

        linked_names: set = set()
        for inp in node_inputs:
            link_id = inp.get("link")
            name    = inp.get("name")
            if link_id is not None and name:
                resolved = resolve_sg_link(str(link_id))
                if resolved is not None:
                    linked_names.add(name)
                    gb_node.set_input(name, resolved)
                else:
                    src = sg_link_map.get(str(link_id))
                    if src and (str(src[0]) == input_node_id or str(src[0]) in sg_muted_ids):
                        pass  # outer not wired or source muted -- fall through to inner widget default
                    else:
                        linked_names.add(name)
                        log.warning("[Subworkflow] subgraph node %s (%s) input %r unresolved", nid, ct, name)

        for wname, val in _get_widget_values(
            ct,
            linked_names,
            widgets_values,
            node_inputs,
            widgets_values_named=node.get("widgets_values_named"),
        ).items():
            gb_node.set_input(wname, val)

    # Publish resolved outputs for any SubworkflowOutput / SubworkflowModifier
    # boundary nodes located inside this subgraph.
    if boundary_ctx and sg_local_fo:
        fo_resolved = boundary_ctx["fo_resolved"]
        for local_nid, full_id in sg_local_fo.items():
            src = sg_fo_src.get(local_nid)
            if src is None and local_nid in sg_local_fi:
                fo_resolved[full_id] = resolve_sg_input_boundary(local_nid)
            elif src is not None:
                fo_resolved[full_id] = resolve_sg_node_slot(src[0], src[1])
            else:
                log.warning("[Subworkflow] Subworkflow Output node=%s inside subgraph has no incoming value link", full_id)
                fo_resolved[full_id] = None

    # Collect output refs from the subgraph's virtual outputNode.
    output_refs = []
    for out_def in sg_outputs_def:
        link_ids = out_def.get("linkIds") or []
        if not link_ids:
            log.warning("[Subworkflow] subgraph output %r has no linkIds", out_def.get("name"))
            output_refs.append(None)
            continue
        src = sg_link_map.get(str(link_ids[0]))
        if src is None:
            log.warning("[Subworkflow] subgraph output link %s not in sg_link_map", link_ids[0])
            output_refs.append(None)
            continue
        output_refs.append(resolve_sg_node_slot(src[0], src[1]))

    return output_refs


def _build_expansion_ui(
    data: dict,
    outer_inputs: dict,
    runtime_inputs_info: list[dict],
    selected_outputs_info: list[dict],
    boundary_inputs_info: list[dict],
    boundary_outputs_info: list[dict],
):
    nodes_list = data.get("nodes", [])
    links_list = data.get("links", [])

    subgraph_defs = _build_subgraph_defs(data)

    parsed_links = [_parse_link(lnk) for lnk in links_list]
    link_map = {lid: (src, ss) for lid, src, ss, _, _ in parsed_links}
    muted_ids = {str(node.get("id")) for node in nodes_list if _is_muted_node(node)}
    bypass_sources = _build_bypass_sources(nodes_list, link_map)
    value_sources = _build_widget_value_sources(nodes_list, subgraph_defs)
    nodes_by_id = {str(node.get("id")): node for node in nodes_list}
    dst_to_src: dict[str, tuple[str, int]] = {}
    for _, src, ss, dst, _ in parsed_links:
        dst_to_src.setdefault(dst, (src, ss))

    _validate_outer_runtime_inputs(runtime_inputs_info, outer_inputs, "UI")

    fi_node_ids  = {inp["node_id"] for inp in boundary_inputs_info}
    fo_node_ids  = {out["node_id"] for out in boundary_outputs_info}
    func_node_ids = fi_node_ids | fo_node_ids
    fo_src = {
        out["node_id"]: _boundary_value_src(out["node_id"], nodes_by_id, link_map, dst_to_src)
        for out in boundary_outputs_info
        if ":" not in str(out["node_id"])
    }

    fi_value = {
        inp["node_id"]: outer_inputs.get(f"swf_in_{i}")
        for i, inp in enumerate(runtime_inputs_info)
    }
    fi_fallback_src: dict[str, tuple[str, int]] = {}
    for inp in boundary_inputs_info:
        if ":" in str(inp["node_id"]):
            continue  # handled inside _expand_subgraph
        src = _boundary_value_src(inp["node_id"], nodes_by_id, link_map, dst_to_src)
        if src is not None:
            fi_fallback_src[inp["node_id"]] = src

    missing = [
        f"swf_in_{i}:{inp['slot_name']}({inp['node_id']})"
        for i, inp in enumerate(runtime_inputs_info)
        if ":" not in str(inp["node_id"])
        and outer_inputs.get(f"swf_in_{i}") is None
        and inp["node_id"] not in fi_fallback_src
    ]
    if missing:
        log.warning("[Subworkflow] missing UI inner input value(s) and fallback link(s): %s", missing)
    log.debug(
        "[Subworkflow] building UI expansion with %d input(s), %d output(s), %d inner node(s), outer_input_keys=%s",
        len(runtime_inputs_info),
        len(selected_outputs_info),
        len(nodes_list),
        sorted(k for k in outer_inputs if k.startswith("swf_in_")),
    )

    graph = GraphBuilder()
    node_refs: dict = {}
    subgraph_nodes: dict[str, tuple[dict, str]] = {}
    subgraph_outputs: dict = {}  # nid -> [output_ref, ...]
    boundary_ctx = {
        "fi_node_ids": fi_node_ids,
        "fo_node_ids": fo_node_ids,
        "fi_value": fi_value,
        "fo_resolved": {},
    }

    def expand_top_subgraph(nid: str, _expanding: set[str] | None = None):
        if nid in subgraph_outputs:
            return subgraph_outputs[nid]
        entry = subgraph_nodes.get(nid)
        if entry is None:
            return None
        if _expanding is None:
            _expanding = set()
        if nid in _expanding:
            raise ValueError(f"Cyclic top-level subgraph dependency at node {nid!r}.")
        _expanding.add(nid)
        sg_node, sg_ct = entry
        refs = _expand_subgraph(
            outer_node=sg_node,
            sg_def=subgraph_defs[sg_ct],
            outer_link_map=link_map,
            outer_resolve_fn=resolve_link,
            graph=graph,
            id_prefix=nid,
            subgraph_defs=subgraph_defs,
            boundary_ctx=boundary_ctx,
            boundary_prefix=nid,
        )
        subgraph_outputs[nid] = refs
        return refs

    def resolve_input_boundary_value(node_id: str, _seen: set | None = None):
        value = fi_value.get(node_id)
        if value is not None:
            return value
        src = fi_fallback_src.get(node_id)
        return resolve_link(src[0], src[1], _seen) if src else None

    def resolve_link(src_node_id: str, src_slot: int, _seen: set | None = None):
        src_node_id = str(src_node_id)
        src_slot = int(src_slot)
        if _seen is None:
            _seen = set()
        key = (src_node_id, src_slot)
        if key in _seen:
            raise ValueError(f"Cyclic link detected in UI workflow at node {src_node_id}:{src_slot}.")
        _seen.add(key)

        if src_node_id in muted_ids:
            log.debug("[Subworkflow] link from muted node %s slot %d ignored", src_node_id, src_slot)
            return None
        if src_node_id in fi_node_ids:
            return resolve_input_boundary_value(src_node_id, _seen)
        if src_node_id in fo_src:
            src = fo_src[src_node_id]
            return resolve_link(src[0], src[1], _seen) if src else None
        if src_node_id in bypass_sources:
            src = bypass_sources[src_node_id].get(src_slot)
            if src is None:
                log.warning("[Subworkflow] bypass node %s slot %d has no source", src_node_id, src_slot)
                return None
            return resolve_link(src[0], src[1], _seen)
        if src_node_id in value_sources:
            return value_sources[src_node_id].get(src_slot)
        if src_node_id in subgraph_nodes:
            refs = expand_top_subgraph(src_node_id)
            return refs[src_slot] if refs and src_slot < len(refs) else None
        ref = node_refs.get(src_node_id)
        if ref is None:
            log.warning("[Subworkflow] node %s slot %d unresolvable", src_node_id, src_slot)
        return ref.out(src_slot) if ref is not None else None

    import nodes as _comfy_nodes

    # Pass 1: register regular inner nodes (skip SWF boundary, muted, bypassed, widget-value, subgraph).
    for node in nodes_list:
        nid = str(node["id"])
        if nid in func_node_ids or nid in muted_ids or nid in bypass_sources or nid in value_sources:
            continue
        ct = _node_class_type(node)
        if not ct:
            log.warning("[Subworkflow] node id=%s has no resolvable class_type, skipping", nid)
            continue
        if ct in subgraph_defs:
            subgraph_nodes[nid] = (node, ct)
            continue  # expanded lazily / in subgraph pass below
        if _is_ui_decoration_node(node, ct, subgraph_defs):
            continue
        if ct not in _comfy_nodes.NODE_CLASS_MAPPINGS:
            log.warning("[Subworkflow] node id=%s type=%r not in NODE_CLASS_MAPPINGS, skipping", nid, ct)
            continue
        gb_node = graph.node(ct, id=nid)
        _hide_expanded_node_display(gb_node)
        node_refs[nid] = gb_node

    # Subgraph expansion pass (runs after pass 1 so node_refs is populated).
    for nid in list(subgraph_nodes):
        expand_top_subgraph(nid)

    # Pass 2: wire inputs for regular inner nodes.
    for node in nodes_list:
        nid = str(node["id"])
        if nid in func_node_ids or nid in muted_ids:
            continue
        gb_node = node_refs.get(nid)
        if gb_node is None:
            continue  # subgraph nodes are not in node_refs

        ct             = _node_class_type(node)
        node_inputs    = node.get("inputs") or []
        widgets_values = node.get("widgets_values") or []

        linked_names: set = set()
        for inp in node_inputs:
            link_id = inp.get("link")
            name    = inp.get("name")
            if link_id is not None and name:
                src = link_map.get(str(link_id))
                if src:
                    resolved = resolve_link(src[0], src[1])
                    if resolved is not None:
                        linked_names.add(name)
                        gb_node.set_input(name, resolved)
                    elif str(src[0]) in muted_ids:
                        pass  # source node is muted -- fall back to widget default
                    else:
                        linked_names.add(name)
                        log.warning("[Subworkflow] node %s (%s) input %r unresolved", nid, ct, name)
                else:
                    linked_names.add(name)
                    log.warning("[Subworkflow] node %s (%s) input %r: link %s not in link_map",
                                nid, ct, name, link_id)

        for wname, val in _get_widget_values(
            ct,
            linked_names,
            widgets_values,
            node_inputs,
            widgets_values_named=node.get("widgets_values_named"),
        ).items():
            gb_node.set_input(wname, val)

    # Collect output refs from Subworkflow Output nodes (top-level or inside subgraphs).
    output_refs = []
    for out in selected_outputs_info:
        out_nid = out["node_id"]
        if out_nid in boundary_ctx["fo_resolved"]:
            ref = boundary_ctx["fo_resolved"][out_nid]
        else:
            src = _boundary_value_src(out_nid, nodes_by_id, link_map, dst_to_src)
            if src is None and out_nid in fi_node_ids:
                ref = resolve_input_boundary_value(out_nid)
            else:
                if src is None:
                    log.warning("[Subworkflow] Subworkflow Output node=%s has no incoming value link", out_nid)
                ref = resolve_link(src[0], src[1]) if src else None
        output_refs.append(ref)

    return output_refs, graph


def _build_expansion_api(
    data: dict,
    outer_inputs: dict,
    runtime_inputs_info: list[dict],
    selected_outputs_info: list[dict],
    boundary_inputs_info: list[dict],
    boundary_outputs_info: list[dict],
):
    _validate_outer_runtime_inputs(runtime_inputs_info, outer_inputs, "API")

    fi_node_ids = {inp["node_id"] for inp in boundary_inputs_info}
    fo_node_ids = {out["node_id"] for out in boundary_outputs_info}
    func_node_ids = fi_node_ids | fo_node_ids

    fi_value = {
        inp["node_id"]: outer_inputs.get(f"swf_in_{i}")
        for i, inp in enumerate(runtime_inputs_info)
    }
    fi_fallback_value = {
        inp["node_id"]: data[inp["node_id"]].get("inputs", {}).get("value")
        for inp in boundary_inputs_info
        if inp["node_id"] in data
    }
    missing = [
        f"swf_in_{i}:{inp['slot_name']}({inp['node_id']})"
        for i, inp in enumerate(runtime_inputs_info)
        if outer_inputs.get(f"swf_in_{i}") is None and fi_fallback_value.get(inp["node_id"]) is None
    ]
    if missing:
        log.warning("[Subworkflow] missing API inner input value(s) and fallback value(s): %s", missing)
    log.debug(
        "[Subworkflow] building API expansion with %d input(s), %d output(s), %d inner node(s), outer_input_keys=%s",
        len(runtime_inputs_info),
        len(selected_outputs_info),
        len([nid for nid in data if not str(nid).startswith("_")]),
        sorted(k for k in outer_inputs if k.startswith("swf_in_")),
    )
    fo_src = {
        out["node_id"]: data[out["node_id"]].get("inputs", {}).get("value")
        for out in boundary_outputs_info
        if out["node_id"] in data
    }

    graph = GraphBuilder()
    node_refs: dict = {}

    def resolve_input_boundary_value(node_id: str, _seen: set | None = None):
        value = fi_value.get(node_id)
        if value is not None:
            return value
        fallback = fi_fallback_value.get(node_id)
        if _is_api_link(fallback):
            return resolve_link(fallback, _seen)
        return fallback

    def resolve_link(link_val, _seen: set | None = None):
        src_id   = str(link_val[0])
        src_slot = int(link_val[1])
        if _seen is None:
            _seen = set()
        key = (src_id, src_slot)
        if key in _seen:
            raise ValueError(f"Cyclic link detected in API workflow at node {src_id}:{src_slot}.")
        _seen.add(key)

        if src_id in fi_node_ids:
            return resolve_input_boundary_value(src_id, _seen)
        if src_id in fo_src:
            src = fo_src[src_id]
            return resolve_link(src, _seen) if _is_api_link(src) else src
        ref = node_refs.get(src_id)
        if ref is None:
            log.warning("[Subworkflow] API node %s slot %d unresolvable", src_id, src_slot)
        return ref.out(src_slot) if ref is not None else None

    for nid, node in data.items():
        if str(nid).startswith("_") or str(nid) in func_node_ids or not isinstance(node, dict):
            continue
        ct = node.get("class_type")
        if ct is None:
            continue
        gb_node = graph.node(ct, id=str(nid))
        _hide_expanded_node_display(gb_node)
        node_refs[str(nid)] = gb_node

    for nid, node in data.items():
        if str(nid).startswith("_") or str(nid) in func_node_ids or not isinstance(node, dict):
            continue
        gb_node = node_refs.get(str(nid))
        if gb_node is None:
            continue
        for inp_name, inp_val in (node.get("inputs") or {}).items():
            if _is_api_link(inp_val):
                resolved = resolve_link(inp_val)
                if resolved is not None:
                    gb_node.set_input(inp_name, resolved)
                else:
                    log.warning("[Subworkflow] API node %s input %r unresolved link %s", nid, inp_name, inp_val)
            else:
                gb_node.set_input(inp_name, inp_val)

    output_refs = []
    for out in selected_outputs_info:
        out_nid = out["node_id"]
        inp_dict = (data.get(out_nid) or {}).get("inputs") or {}
        val = inp_dict.get("value")
        if _is_api_link(val):
            output_refs.append(resolve_link(val))
        elif out_nid in fi_node_ids:
            output_refs.append(resolve_input_boundary_value(out_nid))
        else:
            output_refs.append(val)

    return output_refs, graph
