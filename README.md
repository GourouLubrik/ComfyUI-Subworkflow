# ComfyUI-Subworkflow ![Important](https://img.shields.io/badge/BETA-yellow)

> **Fork Notice (`GourouLubrik/ComfyUI-Subworkflow`)**
> This repository is a fork of [eniewold/ComfyUI-Subworkflow](https://github.com/eniewold/ComfyUI-Subworkflow) maintained at [GourouLubrik/ComfyUI-Subworkflow](https://github.com/GourouLubrik/ComfyUI-Subworkflow).
> **AI Attribution:** All modifications introduced in this fork are fully vibe coded by **Google Gemini 4.0 Neon**.
>
> Key fork additions over upstream `v1.3.0`:
> - Full ComfyUI V3 node API widget resolution inside inner UI workflows (`COMFY_DYNAMICCOMBO_V3`, `COMFY_AUTOGROW_V3`, widget-backed `MultiType`, `widgets_values_named`, `GET_SCHEMA()` fallback, and nested/combo `control_after_generate`) — fixing nodes such as `TextGenerate`.
> - Proper ComfyUI list output propagation (`OUTPUT_IS_LIST` / `is_output_list=True`) across `Subworkflow` boundaries via an internal `SWF_SubworkflowOutputCollector` node, plus per-slot `is_output_list` UI grid-socket indicators.
> - Native ComfyUI outer parameter widgets (`number`, `text`/multiline `customtext`, `toggle`, `combo`) for `INT`, `FLOAT`, `STRING`, `BOOLEAN`, and `COMBO` inputs — visible in ComfyUI's Right Side Panel and Nodes 2.0, with proper `label` and `localized_name` display when externally connected.
> - Deterministic slot ordering via optional `order` widgets on `Subworkflow Input`, `Subworkflow Output`, and `Subworkflow Modifier`.
> - Boundary nodes (`Subworkflow Input` / `Output` / `Modifier`) supported inside native ComfyUI subgraphs (including nested subgraphs).
> - Graph correctness & hardening: muted node (`mode=2`) skipping, type-first bypass (`mode=4`) matching, chained bypasses, explicit `value` socket binding, dead-branch pruning (preserving inner `OUTPUT_NODE`s), recursion/cycle detection, API concrete type inference, multi-user workflows directory + path-traversal blocking, non-blocking async HTTP routes, and SHA-256 content-hash execution caching.

ComfyUI-Subworkflow adds reusable workflow boundaries to ComfyUI. It lets one workflow expose named inputs and outputs, then lets another workflow execute it through a single `Subworkflow` node.

![Example workflow used as inner workflow in Subworkflow node](./assets/readme_usage.png)

----------------

# Subworkflow custom nodes

To control the workflow boundaries, this extension adds several custom nodes: `Subworkflow`, `Subworkflow Input`, and `Subworkflow Output`. 
These nodes work together to load and execute inner workflows while exposing their inputs and outputs on the outer workflow.

To resolve circular reference problems when an inner workflow output needs to be modified and passed back into the inner workflow input, `Subworkflow Modifier` and `Subworkflow Modifier Source` nodes are added as well.

## Node: Subworkflow

Loads a workflow from `ComfyUI/user/default/workflows` and expands it into the current prompt at execution time. The selected inner workflow determines the visible input and output slots on the node.

**Inputs:**
- `workflow`: workflow file to execute (the inner workflow).
- `at execution`: controls whether the inner workflow file is reloaded on every execution or a loaded workflow instance is kept.

Outputs are dynamic and are inferred from the inner workflow's `Subworkflow Output` nodes.

In the example below you can see several workflows are used, and the image to video workflow is used several times:

![Example workflow with several Subworkflow nodes with loaded inner workflows](./assets/readme_wf1.png)
*Example workflow with several Subworkflow nodes with loaded inner workflows*

## Node: Subworkflow (from URL)

Loads a workflow from a URL and expands it into the current prompt at execution time. The selected inner workflow determines the visible input and output slots on the node.

**Inputs:**
- `url`: absolute `http://` or `https://` URL that returns a workflow JSON file.
- `at execution`: controls whether the inner workflow URL is reloaded on every execution or a loaded workflow instance is kept.
- `verify ssl`: controls whether HTTPS certificate validation is enforced while loading from URL (in case of Python SSL certificate issues with certain endpoints, such as GitHub raw URLs). Use with caution and only for trusted sources.

**Outputs:** dynamic and are inferred from the inner workflow's `Subworkflow Output` nodes.

## Node: Subworkflow Input

Marks an input boundary inside a reusable workflow. The `slot_name` widget controls the label shown on the outer `Subworkflow` node. The value type is inferred from the connected node.

When used directly in a normal workflow, `Subworkflow Input` must have its `value` input linked for correct execution.
That linked node is ignored when used as inner workflow inside `Subworkflow`, and the value is instead provided by the outer `Subworkflow` node input. 
If no linked node is attached to the `Subworkflow` input, the linked node of the `Subworkflow Input` is used as fallback. This allows for optional inputs on the inner workflow.
This structure allows for default values to be set on the input, and to use the same workflow as standalone or as inner workflow without changes.

## Node: Subworkflow Output

Marks an output boundary inside a reusable workflow. The `slot_name` widget controls the label shown on the outer `Subworkflow` node. The output type is inferred from the connected value.

`Subworkflow Output` also behaves as a passthrough when other nodes inside the same inner workflow consume its output.

## Node: Subworkflow Modifier

The `Subworkflow Modifier` node allows for modifying a value from the inner workflow and passing it back into the inner workflow without creating circular reference problems.
Used inside the inner workflow and accessed from outer workflow by the `Subworkflow Modifier Source` node.

## Node: Subworkflow Modifier Source

The `Subworkflow Modifier Source` node is used in combination with the `Subworkflow Modifier` node.
Use the native dropdown at the top of the node to select the loaded `Subworkflow` or `Subworkflow (from URL)` whose modifier values should be exposed. The selector is a widget only and has no input socket. The source shares that target node's parsed workflow data and execution settings instead of loading a second independent copy.
This remains a separate outer node to avoid the graph cycle that would arise if the modified value were passed directly from the target `Subworkflow` output back into its input.
The older `Subworkflow Modifier Source (from URL)` node remains available only for compatibility with saved workflows; new workflows should select a URL-backed target from the regular modifier source.
See Features section below for an example of how to use these nodes together.

----------------

# Installation

How get the Subworkflow custom nodes in ComfyUI.

## From ComfyUI Custom Nodes UI

1. Open the ComfyUI Manager
2. Open the Custom Nodes Manager
3. Make sure to remove filters
4. Search for "Subworkflow (re-useable workflows)" and click install.
5. Restart ComfyUI after installation. Browser also require a hard refresh.

## From GitHub Repository

Clone this repository into your ComfyUI custom nodes directory:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/GourouLubrik/ComfyUI-Subworkflow.git comfyui-subworkflow
```

> If you previously installed the upstream package via ComfyUI Manager, uninstall or remove the existing `ComfyUI/custom_nodes/comfyui-subworkflow` (or `ComfyUI-Subworkflow`) folder first so there are no duplicate node registrations.

Restart ComfyUI after installation or after Python changes. Browser-side updates also require a hard refresh. 
Note that there are no library dependencies outside of the standard Python environment bundled with ComfyUI.

**FEEDBACK WELCOME**: This is an early release and work in progress. Expect bugs and breaking changes as I continue development. 
Please report any issues you encounter, especially those unrelated to the known issues below, and share your use cases and feedback. 
Check below on how to get debug messages in the log files. 

## Simple Step-by-Step Usage Example

1. Adjust an (inner) workflow and add one or more `Subworkflow Input` nodes where external values should enter.
2. Add one or more `Subworkflow Output` nodes where values should leave the inner workflow.
3. Set meaningful `slot_name` values on each input and output boundary.
4. Save the inner workflow (keep default folder `ComfyUI/user/default/workflows`).
5. In another workflow, add a `Subworkflow` node and select the saved workflow file (now called the inner workflow).
6. Connect or set value for the input and output slots.

----------------

# Features

Highlights of the current features of this extension. See the example workflows and notes below for more details and use cases.

## Modifier Nodes ![New](https://img.shields.io/badge/NEW-green)

If you want to expose an output from the inner workflow, modify it (for example, add loras to a model), and then pass it back into the inner workflow, you can use the `Subworkflow Modifier` node in combination with `Subworkflow Modifier Source` nodes.
The modifier node takes an input value, passes it through to its output, and also makes it available as a source for modifier sources. On the outer modifier source, select the corresponding loaded `Subworkflow` node. The reference does not add a graph connection, so the source can expose the pre-modifier value without creating a dependency cycle.

![Example workflow using Modifier Nodes](./assets/readme_modifier.png)

## User Value Entry (Native Widgets & Side Panel) ![New](https://img.shields.io/badge/NEW-green)

For `Subworkflow Input` nodes with `INT`, `FLOAT`, `STRING` (single-line or multiline), `BOOLEAN`, or `COMBO` types, the outer `Subworkflow` node exposes a **single native ComfyUI widget** per parameter. Because standard native widgets are used, every parameter appears cleanly in ComfyUI's **Right Side Panel (Parameters)** and **Nodes 2.0**, and externally connected inputs always retain their `slot_name` label.

**How inner fallback vs. override works (no input / reset to default = internal workflow value):**
- **Connected wire always wins:** If another node is wired into an input socket, that connection always takes precedence over the widget value (and the widget is shown disabled while linked).
- **Using the internal workflow's fallback value:** Leave a parameter untouched at its default value—or clear/reset it—to let the inner workflow's fallback node run:
  - **`STRING`:** Leave empty (`""`) or at the inner primitive's default text to use the internal workflow value; type any text to override it.
  - **`COMBO`:** Select `(inner fallback)` to use the internal workflow value; choose any option to override it.
  - **`INT` / `FLOAT`:** Leave at the initial default value (the inner primitive's value, or `0` / schema default for dynamic inner nodes like a randomized seed) to use the internal workflow value; enter another number to override it.
  - **`BOOLEAN`:** Leave at the inner primitive's default state (or `(inner fallback)` when backed by a dynamic inner boolean node) to use the internal workflow value; toggle/select `true` or `false` to override it.
- **One-click reset:** Right-click the `Subworkflow` node and choose **Reset inputs to inner defaults** to restore all unconnected parameters back to their inner workflow fallback values.
- **No inner fallback:** If an inner `Subworkflow Input` has no fallback node connected, the native widget value is always passed directly into the subworkflow.
- **Backwards compatibility:** Workflows saved with older `{ use, val }` override widgets are migrated automatically on load.

![Example usage where one input is linked, one input value is enabled and set, and one is disabled so inner workflow input value is used.](./assets/readme_widgetvalue.png)

----------------

# Notes

Some notes and observations about the behavior and development of this extension.

- Developed and tested with ComfyUI version 0.18.2.
- The `Subworkflow` node sets the input and output parameters when loading the inner workflow. This load is executed when the outer workflow is loaded. When linked nodes do not match the expected input types provided by `Subworkflow Output` and `Subworkflow Input` from inner workflow, the links are severed silently. 
- The `Subworkflow Output` node will not pass through values to it's output when it's used as inner workflow. When the workflow is executed standalone, it will pass through values transparently as expected. 
- The `Subworkflow Input` will ignore any linked nodes to the input values when used as inner workflow. When the workflow is executed standalone, it will use the linked values transparently as expected.
- If the input of a corresponding `Subworkflow Input` on the `Subworkflow` node is not linked, the inner workflow will use the linked node of the `Subworkflow Input` node. This allows for optional inputs on the inner workflow.
- The `Subworkflow` node loads the values from the selected inner workflow as is; including seed numbers. When `at execution` is set to `keep loaded`, the seed value will be updated by the inner workflow if it has a randomize-after-processing node linked to the `Subworkflow Input`. This allows for workflows that need to update their own input values, such as a seed that should randomize on every execution but also be exposed for linking to other nodes.
- The `Subworkflow` node will keep the loaded file untouched, it will never save any changes to the inner workflow back to the file. 
- A large portion of the upstream source code was created using AI assistance.
- All fork modifications in `GourouLubrik/ComfyUI-Subworkflow` (ComfyUI V3 inner-node widget support, ComfyUI list output propagation, bypass type matching, and outer `STRING` validation) are **fully vibe coded by Google Gemini 4.0 Neon**.

### Subworkflow vs Subgraph

**Note:** *Subworkflows are fundametally different from subgraphs. Subworkflow offers a way to reuse entire workflows as nodes in other workflows, while subgraphs are a way to reuse a group of nodes within the same workflow.*

### Use Cases

- Reuse a prompt, sampler, or decode chain across multiple workflows.
- Wrap model-specific pipelines behind a small set of named inputs and outputs.
- Build compact higher-level workflows from tested lower-level workflows.
- Keep experimental graph sections isolated while exposing only the inputs and outputs that matter.
- Share common workflow pieces without copying all nodes into every workflow.

### Supported Shapes

ComfyUI workflow JSON appears in a few different shapes depending on how it was saved and which nodes are used. This extension currently supports:

- UI-format workflows with top-level `nodes` and `links` arrays.
- API-format workflows where each node is keyed by node id and has `class_type` and `inputs`.
- UI-format native ComfyUI subgraphs stored under `definitions.subgraphs`.
- UI node class names stored directly in `node.type`.
- UI node class names stored in `node.properties["Node name for S&R"]` when `node.type` contains a UUID.
- UI links in classic array form: `[id, source_node, source_slot, target_node, target_slot, type]`.
- UI links in object form with `id`, `origin_id`, `origin_slot`, `target_id`, and `target_slot`.
- UI `widgets_values` stored as ordered lists.
- UI `widgets_values` stored as dictionaries keyed by widget/input name.
- Widget-backed `COMBO`, `INT`, `FLOAT`, `STRING`, and `BOOLEAN` inputs, including legacy list-based combo definitions and control-after-generate companion widgets (numeric and `COMBO`).
- ComfyUI V3 node inputs inside inner UI workflows, including `COMFY_DYNAMICCOMBO_V3` with recursive dotted sub-inputs (e.g., `TextGenerate` `sampling_mode.*`), `COMFY_AUTOGROW_V3`, widget-backed `MultiType` inputs, socketless V3 widgets, `widgets_values_named` maps, and `GET_SCHEMA()` fallback.
- ComfyUI list outputs (`is_output_list=True` / `OUTPUT_IS_LIST`) across `Subworkflow Output` and `Subworkflow Modifier` boundaries, including empty lists, scalar outputs, and multi-item lists without cross-slot flattening.
- Bypassed (`mode=4`) inner nodes rewired with type-first socket matching before index fallback.
- Boundary nodes used as passthroughs when other nodes connect to `Subworkflow Input` or `Subworkflow Output` outputs.

`Subworkflow Input` and `Subworkflow Output` boundary names are read from their `slot_name` widget. For UI workflows this can come from either list-style or dictionary-style `widgets_values`; for API workflows it is read from the node's `inputs.slot_name`.

### Known Issues

- [ ] The `Subworkflow` node progress can exceed 100%, sometimes reaching about 200%. Check with the upscale workflow example.
- [ ] Used paths with macro elements are not formatted currectly when used in inner workflow? (use Video Combine node with %date:yyyy-MM-dd%/WAN/Video)
- [ ] Green progress borders appear on more than one node when executing a inner workflow as part of a larger workflow. These borders should be limited to the currently executing node(s) outer workflow.
- [x] ~~The order of inputs/outputs on the `Subworkflow` node is undetermined.~~ Resolved in `v1.3.0+fork.2` with an optional `order` widget on boundary nodes (ascending; ties fall back to node ID).
- [x] ~~When a node `Subworkflow Input` is used inside a subgraph, it will not be detected as a boundary node.~~ Resolved in `v1.3.0+fork.2`: boundary nodes inside native and nested subgraphs are now discovered and expanded.

### Version History

- v1.3.0+fork.3 (GourouLubrik fork, fully vibe coded by Google Gemini 4.0 Neon) - Replaced custom canvas override widgets with single native ComfyUI widgets (`node.addWidget` / `ComfyWidgets.STRING`) so all subworkflow parameters appear in ComfyUI's Right Side Panel and Nodes 2.0; fixed missing labels on externally connected inputs by populating `label` and `localized_name` on slots and widgets; added `has_fallback` / `schema_default` metadata so untouched, empty, or reset-to-default parameters cleanly use internal workflow fallback values (with a right-click **Reset inputs to inner defaults** action and automatic legacy `{use, val}` migration).
- v1.3.0+fork.2 (GourouLubrik fork, fully vibe coded by Google Gemini 4.0 Neon) - Fixed muted (`mode=2`) nodes, explicit `value` socket binding, nested subgraphs, chained bypasses, recursion/cycle detection, dead-branch pruning (preserving `OUTPUT_NODE`s), core primitive defaults, and API concrete type inference; added multi-user workflow path resolution with path-traversal protection, non-blocking async file routes, and SHA-256 content-hash execution caching; added deterministic `order` slot sorting, boundary nodes inside native/nested subgraphs, per-slot `is_output_list` UI grid-socket indicators, and inline outer override widgets for `INT`, `FLOAT`, `STRING` (multiline dialog), `BOOLEAN`, and `COMBO`.
- v1.3.0+fork.1 (GourouLubrik fork, fully vibe coded by Google Gemini 4.0 Neon) - Added full ComfyUI V3 API widget resolution for inner UI workflows (`COMFY_DYNAMICCOMBO_V3` / `TextGenerate`, `COMFY_AUTOGROW_V3`, widget-backed `MultiType`, `widgets_values_named`, `GET_SCHEMA()`, and nested/combo `control_after_generate`); added ComfyUI list output support via internal `SWF_SubworkflowOutputCollector` and `_UnboundedTrueSeq` (`_OUTPUT_IS_LIST`); fixed bypassed (`mode=4`) node rewiring to match socket types first; added early outer `STRING` runtime type validation.
- v1.3.0 - `Subworkflow Modifier Source` now selects a loaded file- or URL-backed `Subworkflow` through a native dropdown, shares its parsed workflow data per execution, and prunes unrelated sampler/output branches to prevent duplicate renders. The URL-specific source remains as deprecated compatibility support.
- v1.2.3 - (re)loading an inner workflow with links updates no longer disconnects all input links; they are now preserved when possible.
- v1.2.2 - Fixed a bug where inner node validation exception were raised due to removal of initial static output slots. 
- v1.2.1 - Removed the maximum number of inputs and outputs on the `Subworkflow` node (was previously set to 8).
- v1.2.0 - Added value entry for primitive `Subworkflow Input` input nodes directly on the `Subworkflow` node. Check README features section for details.
- v1.1.0 - Added `Subworkflow Modifier`, `Subworkflow Modifier Source` (+ from URL) nodes. Combining these nodes in inner and outer workflows allows for circular links between an inner workflow input and output, without circular reference problems. 
- v1.0.1 - UI only nodes are now supported in inner workflows, no longer raising and error when loading.
- v1.0.0 - Initial release of the four custom nodes and workflow loading and execution behavior.

### Debug Logging

*Backend debug logging* is controlled by the `COMFYUI_SUBWORKFLOW_DEBUG` environment variable.

- When set to `true`, trace-style Python logs are enabled.
- When unset or set to `false`, only normal release logs are shown.

When using ComfyUI portable, adjust the launch script and add the following after 'setlocal' line:
```bash
...
setlocal
set COMFYUI_SUBWORKFLOW_DEBUG=1
...
```

*Frontend debug logging* is separate and can be enabled in the browser console:

- Enable it by setting the `swf_debug` item in `localStorage` to `"1"`:

```js
localStorage.setItem("swf_debug", "1")
```
