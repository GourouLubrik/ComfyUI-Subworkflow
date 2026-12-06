# Repository Guidelines

## Project Structure & Module Organization

This repository is a ComfyUI custom node package. Python source files live at the repository root:

- `__init__.py` registers the extension, web directory, nodes, and server routes.
- `nodes.py` defines the V3 `SubworkflowInput`, `SubworkflowOutput`, and `SubworkflowModifier` boundary nodes, plus the internal dev-only `SubworkflowOutputCollector` (`SWF_SubworkflowOutputCollector`) used to preserve list outputs across subgraph expansion.
- `workflow_node.py` defines the V3 `Subworkflow`, `SubworkflowFromURL`, `SubworkflowModifierSource`, and deprecated `SubworkflowModifierSourceFromURL` node wrappers, with dynamic `_RETURN_TYPES` and `_OUTPUT_IS_LIST` (`_UnboundedTrueSeq`).
- `workflow_utils.py` contains workflow loading, I/O discovery, V1/V3 widget alignment, bypass rewiring, and graph expansion logic.
- `server_routes.py` exposes HTTP routes used by the UI extension.
- `js/subworkflow.js` contains browser-side ComfyUI behavior for dynamic slots.

There is currently no dedicated `tests/` directory or bundled asset folder. Keep new runtime code close to the module it supports unless a reusable helper clearly belongs in `workflow_utils.py`.

## Build, Test, and Development Commands

- `python -m py_compile __init__.py nodes.py workflow_node.py workflow_utils.py server_routes.py` checks Python syntax without launching ComfyUI.
- Start ComfyUI normally with this directory installed under `ComfyUI/custom_nodes/`; ComfyUI loads the package through `comfy_entrypoint()`.
- Restart ComfyUI after Python changes. Browser-side changes in `js/subworkflow.js` may also require a hard refresh.

The `pyproject.toml` declares package metadata and Python `>=3.10`, but does not define build, lint, or test scripts.

## Coding Style & Naming Conventions

Use Python 3.10+ syntax and 4-space indentation. Follow the existing style: small modules, explicit imports, descriptive helper names, and ComfyUI-facing constants in uppercase. Node IDs use the `SWF_` prefix, for example `SWF_SubworkflowInput`; display names should be human-readable, for example `Subworkflow`. Node categories should use `Subworkflow` capitalization. Prefer concise comments only where ComfyUI integration behavior is non-obvious.

JavaScript should stay scoped to ComfyUI extension behavior in `js/subworkflow.js`. Match existing naming and avoid broad global state unless required by the ComfyUI frontend API.

## Runtime Behavior Notes

- `Subworkflow`, `Subworkflow Input`, and `Subworkflow Output` are V3 nodes. Do not reintroduce V1 node APIs unless there is a specific compatibility task.
- `Subworkflow` dynamically updates its UI slots from the selected inner workflow through `server_routes.py` and `js/subworkflow.js`.
- The workflow selector uses an empty placeholder value when no workflow is selected.
- The `at execution` option controls whether the inner workflow is reloaded for every execution or kept loaded so ComfyUI-style widget state updates can persist.
- `Subworkflow Input` and `Subworkflow Output` must remain usable as passthrough nodes when the workflow is executed standalone.
- When an inner workflow is expanded, `Subworkflow Input` values come from the outer `Subworkflow` inputs and `Subworkflow Output` values become the outer outputs.
- Preserve support for UI-format workflows, API-format workflows, UI subgraphs, UUID node types resolved through `properties["Node name for S&R"]`, list and object link shapes, list/dictionary `widgets_values`, and `widgets_values_named`.
- Preserve ComfyUI V3 inner-node widget resolution in `workflow_utils.py`: `COMFY_DYNAMICCOMBO_V3` recursive dotted sub-inputs (e.g., `TextGenerate`), `COMFY_AUTOGROW_V3`, widget-backed `MultiType` inputs, socketless V3 widgets, `GET_SCHEMA()` fallback, and nested/combo `control_after_generate` mutations.
- Preserve ComfyUI list output propagation: `build_expansion()` routes linked inner outputs through `SWF_SubworkflowOutputCollector` (`is_input_list=True`, `is_output_list=False`) and wraps direct literals in `[val]`, while outer subworkflow classes expose `_OUTPUT_IS_LIST = _UnboundedTrueSeq()` so `merge_result_data()` unpacks both list and scalar outputs without cross-slot flattening.
- Skip muted (`mode=2`) inner nodes during discovery, validation, control-after-generate, and expansion; match bypassed (`mode=4`) sockets by compatible type first and support chained bypasses.
- Support deterministic slot ordering via optional `order` inputs on boundary nodes, boundary nodes placed inside native/nested subgraphs (using composite `sg_id:node_id` IDs), per-slot `is_output_list` UI metadata (`LiteGraph.GRID_SHAPE`), and single native ComfyUI outer parameter widgets (`node.addWidget` / `ComfyWidgets.STRING`) for `INT`, `FLOAT`, `STRING`, `BOOLEAN`, and `COMBO`.
- Always set both `label` and `localized_name` on dynamic input/output slots and attached native widgets so ComfyUI's Right Side Panel, Nodes 2.0, and externally connected sockets display `slot_name` accurately; keep `_apply_primitive_overrides()` compatible with both native values (`has_fallback` / `schema_default` / `"(inner fallback)"` deferral) and legacy `{use, val}` dicts.
- Use SHA-256 content-hash caching in `fingerprint_inputs()` (falling back to `NaN` when active `control_after_generate` mutations or reload-from-URL require re-execution), enforce path-traversal containment on user workflow directories, and keep `server_routes.py` file I/O off the asyncio event loop via `asyncio.to_thread()`.
- Keep type information on dynamic slots accurate where it is available. Runtime validation (`_validate_outer_runtime_inputs`) should raise clear errors for known concrete type mismatches (such as `VIDEO` and `STRING`) instead of letting confusing downstream errors surface.

## Testing Guidelines

Run the automated unit test suite via `python3 -m unittest discover -s tests -v` (covering `test_workflow_node.py`, `test_workflow_utils.py`, `test_slice1.py`, `test_slice2.py`, and `test_native_widgets.py`) alongside `py_compile` checks and a manual ComfyUI run. Keep new tests under `tests/test_*.py` and restore mocked `sys.modules` in `tearDownClass`.

## Commit & Pull Request Guidelines

Use short imperative commit subjects such as `Fix workflow output slot expansion` or `Add route validation`.

Pull requests should include a clear description, affected nodes or routes, manual validation steps, and screenshots or short recordings for UI changes. Link related issues or README known-issue items when applicable, especially current concerns around progress reporting, optional outputs, path macros, progress borders, and input/output ordering.
