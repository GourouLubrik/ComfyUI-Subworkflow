/**
 * Frontend extension for the Subworkflow nodes.
 *
 * When a workflow source changes, this extension queries the backend for its
 * boundary information and dynamically updates the node's slots. Modifier Source
 * nodes mirror that information from a selected Subworkflow node on the canvas.
 *
 * Input slots are named swf_in_0, swf_in_1, ... (matching the Python backend).
 * Output slots are named out_0, out_1, ...      (matching RETURN_NAMES).
 * Both use display labels from the inner workflow's slot_name values.
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { $el, ComfyDialog } from "../../scripts/ui.js";
import { ComfyWidgets } from "../../scripts/widgets.js";

const NODE_CONFIGS = {
    SWF_Subworkflow: {
        kind: "main",
        widgetName: "workflow",
        refreshWidgetNames: ["workflow"],
        describe: "workflow",
        staticWidgetCount: 2, // workflow, reload_each_execution
        infoPath(value) {
            return `/subworkflow/info?source=file&workflow=${encodeURIComponent(value)}`;
        },
    },
    SWF_SubworkflowFromURL: {
        kind: "main",
        widgetName: "url",
        refreshWidgetNames: ["url", "verify_ssl"],
        describe: "workflow URL",
        staticWidgetCount: 3, // url, verify_ssl, reload_each_execution
        infoPath(value, node) {
            const verifySsl = node?.widgets?.find(w => w.name === "verify_ssl")?.value !== false;
            return `/subworkflow/info?source=url&url=${encodeURIComponent(value)}&verify_ssl=${verifySsl ? "true" : "false"}`;
        },
    },
    SWF_SubworkflowModifierSource: {
        kind: "modifier_source",
        widgetName: "target_subworkflow",
        refreshWidgetNames: ["target_subworkflow"],
        describe: "Subworkflow node",
        staticWidgetCount: 1,
        targetNodeReference: true,
    },
    SWF_SubworkflowModifierSourceFromURL: {
        kind: "modifier_source",
        widgetName: "url",
        refreshWidgetNames: ["url", "verify_ssl"],
        describe: "workflow URL",
        infoPath(value, node) {
            const verifySsl = node?.widgets?.find(w => w.name === "verify_ssl")?.value !== false;
            return `/subworkflow/info?source=url&url=${encodeURIComponent(value)}&verify_ssl=${verifySsl ? "true" : "false"}`;
        },
    },
};
const LOG = "[SWF]";
const DEBUG = window.localStorage?.getItem("swf_debug") === "1";
let workflowErrorDialog = null;
let lastWorkflowErrorKey = null;

const debugLog = (...args) => {
    if (DEBUG) console.log(LOG, ...args);
};

const debugWarn = (...args) => {
    if (DEBUG) console.warn(LOG, ...args);
};


const TARGET_SEPARATOR = " | ";
const TARGET_NODE_TYPES = new Set(["SWF_Subworkflow", "SWF_SubworkflowFromURL"]);

function targetIdFromValue(value) {
    return String(value || "").split(TARGET_SEPARATOR, 1)[0].trim();
}

function targetNodes() {
    return (app.graph?._nodes || []).filter(node => TARGET_NODE_TYPES.has(node?.comfyClass));
}

function targetSourceValue(node) {
    const config = NODE_CONFIGS[node?.comfyClass];
    return node?.widgets?.find(widget => widget.name === config?.widgetName)?.value || "";
}

function targetReferenceLabel(node) {
    const title = node?.title || node?.type || node?.comfyClass || "Subworkflow";
    const source = targetSourceValue(node);
    return [String(node?.id ?? ""), title, source].filter(Boolean).join(TARGET_SEPARATOR);
}

function findTargetNode(value) {
    const targetId = targetIdFromValue(value);
    return targetNodes().find(node => String(node.id) === targetId) || null;
}

function normalizeTargetReference(value) {
    const directTarget = findTargetNode(value);
    if (directTarget) return targetReferenceLabel(directTarget);

    // Migrate legacy Modifier Source nodes that stored a file name directly.
    const legacyValue = String(value || "");
    if (!legacyValue || legacyValue.includes(TARGET_SEPARATOR)) return legacyValue;
    const matches = targetNodes().filter(node => String(targetSourceValue(node)) === legacyValue);
    return matches.length === 1 ? targetReferenceLabel(matches[0]) : legacyValue;
}

function configureTargetSelector(node) {
    const widget = node?.widgets?.find(item => item.name === "target_subworkflow");
    if (!widget) return null;


    widget.label = "Subworkflow node";
    widget.options = {
        ...(widget.options || {}),
        values: () => ["", ...targetNodes().map(targetReferenceLabel)],
    };
    widget.value = normalizeTargetReference(widget.value);
    return widget;
}

function refreshReferencedModifierSources(targetNode, info) {
    if (!targetNode || !info) return;
    for (const sourceNode of (app.graph?._nodes || [])) {
        if (sourceNode?.comfyClass !== "SWF_SubworkflowModifierSource") continue;
        const widget = configureTargetSelector(sourceNode);
        if (!widget || targetIdFromValue(widget.value) !== String(targetNode.id)) continue;
        widget.value = targetReferenceLabel(targetNode);
        applyWorkflowInfo(sourceNode, info, NODE_CONFIGS.SWF_SubworkflowModifierSource);
    }
}

debugLog("extension module loaded", {
    configuredNodeTypes: Object.keys(NODE_CONFIGS),
});

function slotSummary(slots) {
    return (slots || []).map((slot, index) => ({
        index,
        name: slot?.name,
        label: slot?.label,
        type: slot?.type,
        shape: slot?.shape,
        links: slot?.links,
        link: slot?.link,
    }));
}

function swfSlotType(info) {
    return info?.type || "*";
}

function cloneSize(size) {
    return Array.isArray(size) && size.length >= 2 ? [size[0], size[1]] : null;
}

function setNodeSizeAtLeast(node, minSize) {
    const current = cloneSize(node.size);
    if (!current || !minSize) return;
    node.setSize([
        Math.max(current[0], minSize[0]),
        Math.max(current[1], minSize[1]),
    ]);
}

function clearWorkflowError() {
    lastWorkflowErrorKey = null;
    if (
        workflowErrorDialog &&
        workflowErrorDialog.element &&
        workflowErrorDialog.element.style.display !== "none" &&
        typeof workflowErrorDialog.close === "function"
    ) {
        workflowErrorDialog.close();
    }
}

function showWorkflowError(config, value, message) {
    const text = String(message || `Unable to load ${config.describe}`);
    const key = `${config.describe}\n${value || ""}\n${text}`;
    if (key === lastWorkflowErrorKey) return;
    lastWorkflowErrorKey = key;

    if (!workflowErrorDialog) {
        workflowErrorDialog = new ComfyDialog();
    }

    workflowErrorDialog.show(
        $el("div", {
            style: {
                display: "flex",
                flexDirection: "column",
                gap: "10px",
                maxWidth: "720px",
            },
        }, [
            $el("h3", {
                textContent: "Subworkflow load failed",
                style: {
                    margin: "0",
                    color: "#fff",
                    fontFamily: "sans-serif",
                },
            }),
            $el("div", {
                textContent: `Could not load ${config.describe}${value ? `: ${value}` : ""}`,
                style: {
                    color: "#ddd",
                    fontFamily: "sans-serif",
                    overflowWrap: "anywhere",
                },
            }),
            $el("pre", {
                textContent: text,
                style: {
                    margin: "0",
                    padding: "10px",
                    whiteSpace: "pre-wrap",
                    overflowWrap: "anywhere",
                    maxHeight: "320px",
                    overflow: "auto",
                    color: "#fff",
                    background: "#221111",
                    border: "1px solid #6f2b2b",
                    borderRadius: "4px",
                },
            }),
        ])
    );
}

async function fetchWorkflowInfo(config, value, node) {
    if (!value) {
        debugLog(`fetchWorkflowInfo: skipping empty ${config.describe} value`);
        clearWorkflowError();
        return null;
    }
    if (config.targetNodeReference) {
        const widget = configureTargetSelector(node);
        const target = findTargetNode(widget?.value || value);
        if (!target) {
            showWorkflowError(
                config,
                value,
                "The selected Subworkflow node is missing. Select a loaded Subworkflow node from the dropdown.",
            );
            return null;
        }

        const targetConfig = NODE_CONFIGS[target.comfyClass];
        const sourceValue = targetSourceValue(target);
        if (!targetConfig || !sourceValue) {
            showWorkflowError(
                config,
                value,
                "The selected Subworkflow node has no workflow source configured.",
            );
            return null;
        }

        const info = target.__swfWorkflowInfo
            || await fetchWorkflowInfo(targetConfig, sourceValue, target);
        if (info) {
            clearWorkflowError();
            target.__swfWorkflowInfo = info;
            if (widget) widget.value = targetReferenceLabel(target);
        }
        return info;
    }

    const path = config.infoPath(value, node);
    debugLog(`fetchWorkflowInfo: fetching info for ${config.describe}`, {
        value,
        path,
    });
    try {
        const resp = await api.fetchApi(path);
        debugLog(`fetchWorkflowInfo: response status ${resp.status} for "${value}"`, {
            url: resp.url,
            redirected: resp.redirected,
        });
        let data = null;
        try {
            data = await resp.json();
            debugLog("fetchWorkflowInfo: response payload", data);
        } catch (e) {
            debugWarn(`fetchWorkflowInfo: failed to parse JSON response for "${value}"`, e);
        }
        if (!resp.ok) {
            debugWarn(`fetchWorkflowInfo: HTTP ${resp.status} for "${value}"`);
            showWorkflowError(config, value, data?.error || `HTTP ${resp.status} while loading ${config.describe}`);
            return null;
        }
        if (!data) {
            const message = `Invalid response while loading ${config.describe}: expected JSON`;
            debugWarn(`fetchWorkflowInfo: ${message}`);
            showWorkflowError(config, value, message);
            return null;
        }
        if (data.error) {
            debugWarn(`fetchWorkflowInfo: server error for "${value}":`, data.error);
            showWorkflowError(config, value, data.error);
            return null;
        }
        clearWorkflowError();
        debugLog(`fetchWorkflowInfo: got ${data.inputs.length} input(s), ${data.outputs.length} output(s) for "${value}"`);
        return data;
    } catch (e) {
        console.error(LOG, "fetchWorkflowInfo: fetch failed:", e);
        showWorkflowError(config, value, e);
        return null;
    }
}

function _setSlotMeta(slot, info) {
    if (!slot || !info) return;
    const label = String(info.slot_name || slot.name || "");
    slot.label = label;
    slot.localized_name = label;
    slot.type = swfSlotType(info);
}

function updateInputSlots(node, inputs) {
    debugLog("updateInputSlots: before", slotSummary(node.inputs));
    if (node.inputs) {
        for (let i = node.inputs.length - 1; i >= 0; i--) {
            if (node.inputs[i].name?.startsWith("swf_in_")) node.removeInput(i);
        }
    }
    inputs.forEach((inp, i) => {
        debugLog(`updateInputSlots: adding swf_in_${i}`, inp);
        const label = String(inp.slot_name || `swf_in_${i}`);
        node.addInput(`swf_in_${i}`, swfSlotType(inp), {
            label,
            localized_name: label,
        });
    });
    debugLog("updateInputSlots: after", slotSummary(node.inputs));
}

function swfOutputShape(info) {
    return info?.is_output_list ? (LiteGraph.GRID_SHAPE ?? 6) : undefined;
}

function updateOutputSlots(node, outputs) {
    const needCount = outputs.length;
    debugLog("updateOutputSlots: before", slotSummary(node.outputs));

    for (let i = (node.outputs || []).length - 1; i >= 0; i--) {
        const out = node.outputs[i];
        if (!/^out_\d+$/.test(out?.name)) continue;
        const idx = parseInt(out.name.slice(4));
        if (idx >= needCount) {
            debugLog(`updateOutputSlots: removing ${out.name} at index ${i}`);
            node.outputs.splice(i, 1);
        }
    }

    let n = 0;
    for (const out of (node.outputs || [])) {
        if (/^out_\d+$/.test(out.name) && n < needCount) {
            debugLog(`updateOutputSlots: updating ${out.name}`, outputs[n]);
            const label = String(outputs[n].slot_name || out.name);
            out.label = label;
            out.localized_name = label;
            out.type = swfSlotType(outputs[n]);
            const shape = swfOutputShape(outputs[n]);
            if (shape != null) {
                out.shape = shape;
            } else {
                delete out.shape;
            }
            n++;
        }
    }

    for (let i = n; i < needCount; i++) {
        debugLog(`updateOutputSlots: adding out_${i}`, outputs[i]);
        const label = String(outputs[i].slot_name || `out_${i}`);
        const extra = { label, localized_name: label };
        const shape = swfOutputShape(outputs[i]);
        if (shape != null) extra.shape = shape;
        node.addOutput(`out_${i}`, swfSlotType(outputs[i]), extra);
    }

    debugLog(`updateOutputSlots: ${needCount} slot(s), after`, slotSummary(node.outputs));
}

function getModifierSourceInputs(info, selectedModifier) {
    return [];
}

function updateModifierSourceOutputs(node, modifiers) {
    updateOutputSlots(node, modifiers || []);
}

const SWF_FALLBACK_SENTINEL = "(inner fallback)";
const OVERRIDABLE_TYPES = new Set(["INT", "FLOAT", "STRING", "BOOLEAN", "COMBO"]);

function isOverridableInput(inp) {
    return OVERRIDABLE_TYPES.has(inp?.type);
}

function _usesDynamicBooleanCombo(inp) {
    return inp?.type === "BOOLEAN" && Boolean(inp?.has_fallback) && inp?.default == null;
}

function defaultOverrideValue(inp) {
    const t = inp?.type;
    const hasFallback = Boolean(inp?.has_fallback);

    if (t === "COMBO") {
        if (Array.isArray(inp?.options) && inp.options.length > 0) {
            if (hasFallback) return SWF_FALLBACK_SENTINEL;
            if (inp?.default != null) return inp.default;
            if (inp?.schema_default != null) return inp.schema_default;
            return inp.options[0];
        }
        if (inp?.default != null) return String(inp.default);
        return hasFallback ? "" : String(inp?.schema_default ?? "");
    }

    if (t === "BOOLEAN") {
        if (_usesDynamicBooleanCombo(inp)) return SWF_FALLBACK_SENTINEL;
        if (inp?.default != null) return Boolean(inp.default);
        if (inp?.schema_default != null) return Boolean(inp.schema_default);
        return false;
    }

    if (t === "STRING") {
        if (inp?.default != null) return String(inp.default);
        if (hasFallback) return "";
        return inp?.schema_default != null ? String(inp.schema_default) : "";
    }

    if (t === "INT") {
        const raw = inp?.default ?? inp?.schema_default ?? 0;
        const n = Number(raw);
        return Number.isFinite(n) ? Math.round(n) : 0;
    }

    if (t === "FLOAT") {
        const raw = inp?.default ?? inp?.schema_default ?? 0.0;
        const n = Number(raw);
        return Number.isFinite(n) ? n : 0.0;
    }

    return "";
}

function _coerceNativeSavedValue(raw, inp, defaultVal) {
    const t = inp?.type;
    if (raw === undefined || raw === null) return defaultVal;

    // Migrate legacy { use: bool, val: any } override objects seamlessly.
    if (typeof raw === "object" && "use" in raw) {
        if (!raw.use) return defaultVal;
        return _coerceNativeSavedValue(raw.val, inp, defaultVal);
    }

    if (raw === SWF_FALLBACK_SENTINEL) {
        if (t === "COMBO" || _usesDynamicBooleanCombo(inp)) return SWF_FALLBACK_SENTINEL;
        return defaultVal;
    }

    if (t === "INT") {
        const n = Number(raw);
        return Number.isFinite(n) ? Math.round(n) : defaultVal;
    }
    if (t === "FLOAT") {
        const n = Number(raw);
        return Number.isFinite(n) ? n : defaultVal;
    }
    if (t === "BOOLEAN") {
        if (_usesDynamicBooleanCombo(inp)) {
            if (raw === true || String(raw).toLowerCase() === "true") return "true";
            if (raw === false || String(raw).toLowerCase() === "false") return "false";
            return SWF_FALLBACK_SENTINEL;
        }
        if (typeof raw === "string") {
            const low = raw.trim().toLowerCase();
            if (low === "true" || low === "1") return true;
            if (low === "false" || low === "0") return false;
        }
        return Boolean(raw);
    }
    if (t === "STRING") {
        return String(raw);
    }
    if (t === "COMBO") {
        return raw;
    }
    return raw;
}

function _removeOverrideWidgets(node) {
    if (!Array.isArray(node?.widgets)) return;
    for (let i = node.widgets.length - 1; i >= 0; i--) {
        const w = node.widgets[i];
        if (!w?.name?.startsWith("swf_override_")) continue;
        try {
            w.onRemove?.();
        } catch (e) {
            debugWarn("_removeOverrideWidgets: onRemove failed", e);
        }
        if (w.element?.parentNode) w.element.parentNode.removeChild(w.element);
        if (w.inputEl?.parentNode) w.inputEl.parentNode.removeChild(w.inputEl);
        node.widgets.splice(i, 1);
    }
}

function _syncLinkedWidgetState(node) {
    if (!Array.isArray(node?.widgets)) return;
    for (const w of node.widgets) {
        if (!w?.name?.startsWith("swf_override_")) continue;
        const slotIdx = parseInt(w.name.slice("swf_override_".length));
        const slot = node.inputs?.find(s => s.name === `swf_in_${slotIdx}`);
        const linked = slot?.link != null;
        w.disabled = linked;
        if (w.inputEl) w.inputEl.disabled = linked;
        if (slot && w.__swfSlotName) {
            slot.label = w.__swfSlotName;
            slot.localized_name = w.__swfSlotName;
        }
    }
}

/**
 * Create a single native ComfyUI widget (number, text/customtext, toggle, or combo)
 * for an overridable input parameter so it appears cleanly in ComfyUI's Right Side
 * Panel, Nodes 2.0, and the canvas, while keeping proper labels when externally wired.
 */
function _makeNativeOverrideWidget(node, slotIndex, inp, initVal, defaultVal, isStub = false) {
    const widgetName = `swf_override_${slotIndex}`;
    const displayLabel = String(inp?.slot_name || `swf_in_${slotIndex}`);
    const inpType = inp?.type;
    const hasFallback = Boolean(inp?.has_fallback);

    const onChange = (val) => {
        app.graph?.setDirtyCanvas?.(true, false);
        return val;
    };

    let widget = null;

    if (inpType === "INT") {
        const rawStep = (typeof inp.step === "number" && inp.step > 0) ? inp.step : 1;
        const minVal = typeof inp.min === "number" ? inp.min : -2147483648;
        const maxVal = typeof inp.max === "number" ? inp.max : 2147483647;
        widget = node.addWidget("number", widgetName, initVal, (v) => {
            const rounded = Math.round(Number(v));
            if (Number.isFinite(rounded) && widget) widget.value = rounded;
            return onChange(rounded);
        }, {
            min: minVal,
            max: maxVal,
            step: rawStep * 10,
            step2: rawStep,
            precision: 0,
            round: 1,
            default: defaultVal,
        });
    } else if (inpType === "FLOAT") {
        const rawStep = (typeof inp.step === "number" && inp.step > 0) ? inp.step : 0.1;
        const minVal = typeof inp.min === "number" ? inp.min : -1e9;
        const maxVal = typeof inp.max === "number" ? inp.max : 1e9;
        widget = node.addWidget("number", widgetName, initVal, onChange, {
            min: minVal,
            max: maxVal,
            step: rawStep * 10,
            step2: rawStep,
            precision: 3,
            default: defaultVal,
        });
    } else if (inpType === "BOOLEAN") {
        if (_usesDynamicBooleanCombo(inp)) {
            const values = [SWF_FALLBACK_SENTINEL, "true", "false"];
            const chosen = values.includes(initVal) ? initVal : SWF_FALLBACK_SENTINEL;
            widget = node.addWidget("combo", widgetName, chosen, onChange, {
                values,
                default: SWF_FALLBACK_SENTINEL,
            });
        } else {
            widget = node.addWidget("toggle", widgetName, Boolean(initVal), onChange, {
                on: "true",
                off: "false",
                default: Boolean(defaultVal),
            });
        }
    } else if (inpType === "COMBO") {
        if (Array.isArray(inp.options) && inp.options.length > 0) {
            const values = hasFallback
                ? [SWF_FALLBACK_SENTINEL, ...inp.options]
                : [...inp.options];
            const chosen = values.includes(initVal) ? initVal : defaultVal;
            widget = node.addWidget("combo", widgetName, chosen, onChange, {
                values,
                default: defaultVal,
            });
        } else {
            widget = node.addWidget("text", widgetName, String(initVal ?? ""), onChange, {
                default: String(defaultVal ?? ""),
                placeholder: hasFallback ? SWF_FALLBACK_SENTINEL : "",
            });
        }
    } else if (inpType === "STRING") {
        const strDefault = String(defaultVal ?? "");
        const strInit = String(initVal ?? "");
        if (!isStub && inp.multiline && typeof ComfyWidgets?.STRING === "function") {
            const created = ComfyWidgets.STRING(
                node,
                widgetName,
                [
                    "STRING",
                    {
                        multiline: true,
                        default: strDefault,
                        placeholder: hasFallback ? SWF_FALLBACK_SENTINEL : "",
                    },
                ],
                app
            );
            widget = created?.widget ?? created;
            if (widget) {
                widget.value = strInit;
                if (widget.inputEl && hasFallback && !widget.inputEl.placeholder) {
                    widget.inputEl.placeholder = SWF_FALLBACK_SENTINEL;
                }
            }
        } else {
            widget = node.addWidget("text", widgetName, strInit, onChange, {
                default: strDefault,
                placeholder: hasFallback ? SWF_FALLBACK_SENTINEL : "",
            });
        }
    }

    if (widget) {
        widget.label = displayLabel;
        widget.localized_name = displayLabel;
        widget.options = { ...(widget.options || {}), label: displayLabel };
        widget.__swfDefaultValue = defaultVal;
        widget.__swfSlotIndex = slotIndex;
        widget.__swfSlotName = displayLabel;
        widget.__swfIsOverride = true;
    }
    return widget;
}

function _resetOverrideWidgetsToDefaults(node) {
    if (!Array.isArray(node?.widgets)) return;
    let changed = 0;
    for (const w of node.widgets) {
        if (!w?.name?.startsWith("swf_override_")) continue;
        const slotIdx = parseInt(w.name.slice("swf_override_".length));
        const slot = node.inputs?.find(s => s.name === `swf_in_${slotIdx}`);
        if (slot?.link != null) continue;
        if (w.__swfDefaultValue !== undefined) {
            w.value = w.__swfDefaultValue;
            w.callback?.(w.value);
            changed += 1;
        }
    }
    if (changed > 0) {
        app.graph?.setDirtyCanvas?.(true, true);
    }
}

/**
 * Synchronise native parameter widgets for all overridable input slots
 * (INT, FLOAT, STRING, BOOLEAN, COMBO).
 *
 * Removes stale swf_override_* widgets, clears stale slot.widget references on
 * non-overridable slots, adds one native widget (swf_override_i) per overridable
 * slot, and ensures both slot.label and slot.localized_name match inp.slot_name.
 */
function _syncOverrideWidgets(node, inputs, config, pendingOverrideValues) {
    if (config?.kind !== "main") return;

    _removeOverrideWidgets(node);

    const isMap = pendingOverrideValues instanceof Map;
    let pendingOffset = 0;

    inputs.forEach((inp, i) => {
        const slot = node.inputs?.find(s => s.name === `swf_in_${i}`);
        if (slot) _setSlotMeta(slot, inp);

        if (!isOverridableInput(inp)) {
            if (slot?.widget?.name?.startsWith("swf_override_")) {
                delete slot.widget;
            }
            return;
        }

        const defaultVal = defaultOverrideValue(inp);
        let savedRaw = undefined;
        if (isMap) {
            savedRaw = pendingOverrideValues.get(i);
        } else if (Array.isArray(pendingOverrideValues)) {
            savedRaw = pendingOverrideValues[pendingOffset];
            pendingOffset += 1;
        }

        const initVal = _coerceNativeSavedValue(savedRaw, inp, defaultVal);
        const widget = _makeNativeOverrideWidget(node, i, inp, initVal, defaultVal, false);

        if (slot && widget) {
            slot.widget = { name: widget.name };
        }
    });

    _syncLinkedWidgetState(node);
}

function applyWorkflowInfo(node, info, config) {
    if (!info) {
        debugWarn("applyWorkflowInfo: no workflow info to apply", { nodeId: node.id });
        return;
    }
    node.__swfWorkflowInfo = info;
    const { inputs = [], outputs = [] } = info;
    debugLog(`applyWorkflowInfo: ${inputs.length} input(s), ${outputs.length} output(s)`, {
        nodeId: node.id,
        currentInputs: slotSummary(node.inputs),
        currentOutputs: slotSummary(node.outputs),
    });
    if (config?.kind === "modifier_source") {
        updateInputSlots(node, []);
        updateModifierSourceOutputs(node, info.modifiers || []);
    } else {
        updateInputSlots(node, inputs);
        updateOutputSlots(node, outputs);
        _syncOverrideWidgets(node, inputs, config, null);
    }
    setNodeSizeAtLeast(node, node.computeSize());
    app.graph.setDirtyCanvas(true, true);
    if (TARGET_NODE_TYPES.has(node?.comfyClass)) {
        refreshReferencedModifierSources(node, info);
    }
}

function applyWorkflowInfoOnLoad(node, info, savedInputCount, savedSize, config, pendingOverrideValues) {
    if (!info) {
        debugWarn("applyWorkflowInfoOnLoad: no workflow info to apply", { nodeId: node.id, savedInputCount });
        return;
    }
    node.__swfWorkflowInfo = info;
    const { inputs = [], outputs = [] } = info;
    debugLog(`applyWorkflowInfoOnLoad: server=${inputs.length}in/${outputs.length}out, savedInputs=${savedInputCount}`, {
        nodeId: node.id,
        currentInputs: slotSummary(node.inputs),
        currentOutputs: slotSummary(node.outputs),
    });

    if (config?.kind === "modifier_source") {
        const sourceInputs = [];
        if (savedInputCount === sourceInputs.length) {
            debugLog("applyWorkflowInfoOnLoad: modifier source input count matches, updating labels only");
            let idx = 0;
            for (const inp of (node.inputs || [])) {
                if (inp.name?.startsWith("swf_in_") && idx < sourceInputs.length) {
                    _setSlotMeta(inp, sourceInputs[idx]);
                    idx++;
                }
            }
        } else {
            debugLog(`applyWorkflowInfoOnLoad: modifier source input count changed (${savedInputCount}->${sourceInputs.length}), full refresh`);
            updateInputSlots(node, sourceInputs);
        }
        updateModifierSourceOutputs(node, info.modifiers || []);
    } else if (savedInputCount === inputs.length) {
        debugLog("applyWorkflowInfoOnLoad: input count matches, updating labels only");
        let idx = 0;
        for (const inp of (node.inputs || [])) {
            if (inp.name?.startsWith("swf_in_") && idx < inputs.length) {
                _setSlotMeta(inp, inputs[idx]);
                idx++;
            }
        }
        // Sync native parameter widgets now that server metadata has arrived.
        _syncOverrideWidgets(node, inputs, config, pendingOverrideValues);
    } else {
        debugLog(`applyWorkflowInfoOnLoad: input count changed (${savedInputCount}->${inputs.length}), smart update`);
        // Update existing slots in-place to preserve links, then add/remove only what changed.
        let idx = 0;
        for (const inp of (node.inputs || [])) {
            if (inp.name?.startsWith("swf_in_") && idx < inputs.length) {
                _setSlotMeta(inp, inputs[idx]);
                idx++;
            }
        }
        if (inputs.length > savedInputCount) {
            for (let i = savedInputCount; i < inputs.length; i++) {
                const label = String(inputs[i].slot_name || `swf_in_${i}`);
                node.addInput(`swf_in_${i}`, swfSlotType(inputs[i]), {
                    label,
                    localized_name: label,
                });
            }
        } else {
            if (node.inputs) {
                for (let i = node.inputs.length - 1; i >= 0; i--) {
                    const nm = node.inputs[i].name;
                    if (!nm?.startsWith("swf_in_")) continue;
                    if (parseInt(nm.slice(7)) >= inputs.length) node.removeInput(i);
                }
            }
        }
        _syncOverrideWidgets(node, inputs, config, pendingOverrideValues);
    }

    if (config?.kind !== "modifier_source") {
        updateOutputSlots(node, outputs);
    }

    if (savedSize) {
        debugLog("applyWorkflowInfoOnLoad: restoring saved node size", savedSize);
        node.setSize(savedSize);
    } else {
        setNodeSizeAtLeast(node, node.computeSize());
    }
    app.graph.setDirtyCanvas(true, true);
    if (TARGET_NODE_TYPES.has(node?.comfyClass)) {
        refreshReferencedModifierSources(node, info);
    }
}

app.registerExtension({
    name: "SWF.Subworkflow",

    async beforeRegisterNodeDef(nodeType, nodeData) {
        const config = NODE_CONFIGS[nodeData.name];
        if (!config) {
            if (String(nodeData.name || "").startsWith("SWF_")) {
                debugLog("beforeRegisterNodeDef: ignoring unconfigured SWF node", nodeData.name);
            }
            return;
        }

        debugLog("beforeRegisterNodeDef: patching", nodeData.name, nodeData);

        const origOnConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function (serializedNode) {
            debugLog("onConfigure: restoring node from saved workflow", {
                nodeType: nodeData.name,
                nodeId: this.id,
                serializedWidgetValues: serializedNode?.widgets_values,
                serializedProperties: serializedNode?.properties,
                serializedInputCount: serializedNode?.inputs?.length,
                serializedOutputCount: serializedNode?.outputs?.length,
            });

            const savedInputCount = (serializedNode.inputs || [])
                .filter(i => i.name?.startsWith("swf_in_")).length;
            const savedSize = cloneSize(serializedNode.size);
            debugLog(`onConfigure: serialized node has ${savedInputCount} dynamic input(s)`);

            // Stash override widget values that follow the static widgets in widgets_values,
            // indexed by slot number so upgrading workflows saved before STRING/BOOLEAN/COMBO
            // inline overrides existed never shifts existing INT/FLOAT override values.
            const staticCount = config.staticWidgetCount ?? 0;
            const rawPendingOverrides = (serializedNode.widgets_values || []).slice(staticCount);
            const pendingOverrideValues = new Map();

            const serializedSwfInputs = (serializedNode.inputs || [])
                .filter(sinp => sinp.name?.startsWith("swf_in_"));
            const existingWidgetInputs = serializedSwfInputs
                .filter(sinp => sinp.widget?.name?.startsWith("swf_override_"));

            if (existingWidgetInputs.length > 0) {
                existingWidgetInputs.forEach((sinp, idx) => {
                    const slotIdx = parseInt(sinp.name.slice(7)); // "swf_in_".length === 7
                    if (idx < rawPendingOverrides.length) {
                        pendingOverrideValues.set(slotIdx, rawPendingOverrides[idx]);
                    }
                });
            } else if (rawPendingOverrides.length > 0) {
                // Legacy fallback: map sequentially to INT/FLOAT inputs
                let legacyIdx = 0;
                for (const sinp of serializedSwfInputs) {
                    if (sinp.type !== "INT" && sinp.type !== "FLOAT") continue;
                    if (legacyIdx < rawPendingOverrides.length) {
                        const slotIdx = parseInt(sinp.name.slice(7));
                        pendingOverrideValues.set(slotIdx, rawPendingOverrides[legacyIdx++]);
                    }
                }
            }
            debugLog(`onConfigure: stashed ${pendingOverrideValues.size} pending override value(s)`, {
                staticCount,
                rawPendingOverrides,
            });

            // Prepare overridable slots so origOnConfigure sees both the link AND slot.widget
            // together in the serialized data. Without this patch, old workflows arrive with
            // no slot.widget on newly overridable inputs; setting slot.widget later would cause
            // ComfyUI to drop existing links.
            if (config?.kind === "main") {
                _removeOverrideWidgets(this);
                let stubCount = 0;
                const alignedWidgetValues = (serializedNode.widgets_values || []).slice(0, staticCount);
                for (const sinp of serializedSwfInputs) {
                    const displayLabel = String(sinp.label || sinp.localized_name || sinp.name);
                    sinp.label = displayLabel;
                    sinp.localized_name = displayLabel;
                    if (!OVERRIDABLE_TYPES.has(sinp.type)) continue;
                    const slotIdx = parseInt(sinp.name.slice(7));
                    const saved = pendingOverrideValues.get(slotIdx);
                    const stubInp = {
                        type: sinp.type,
                        slot_name: displayLabel,
                        default: null,
                        has_fallback: false,
                    };
                    const defaultVal = defaultOverrideValue(stubInp);
                    const initVal = _coerceNativeSavedValue(saved, stubInp, defaultVal);
                    _makeNativeOverrideWidget(this, slotIdx, stubInp, initVal, defaultVal, true);
                    alignedWidgetValues.push(initVal);
                    if (!sinp.widget) {
                        sinp.widget = { name: `swf_override_${slotIdx}` };
                    }
                    stubCount += 1;
                }
                if (Array.isArray(serializedNode.widgets_values) && stubCount > 0) {
                    serializedNode.widgets_values = alignedWidgetValues;
                }
                debugLog(`onConfigure: prepared ${stubCount} native override stub(s) before origOnConfigure`);
            }

            if (origOnConfigure) origOnConfigure.call(this, serializedNode);
            if (config.targetNodeReference) configureTargetSelector(this);
            debugLog("onConfigure: after original handler", {
                nodeType: nodeData.name,
                nodeId: this.id,
                widgets: (this.widgets || []).map(w => ({
                    name: w.name,
                    value: w.value,
                    type: w.type,
                    hasCallback: !!w.callback,
                })),
            });

            const widget = this.widgets?.find(w => w.name === config.widgetName);
            const sourceValue = widget?.value;
            debugLog(`onConfigure: ${config.widgetName} widget value =`, sourceValue, {
                nodeType: nodeData.name,
                nodeId: this.id,
                widgets: (this.widgets || []).map(w => ({ name: w.name, value: w.value, type: w.type })),
                inputs: slotSummary(this.inputs),
                outputs: slotSummary(this.outputs),
            });

            if (sourceValue) {
                fetchWorkflowInfo(config, sourceValue, this).then(info => {
                    applyWorkflowInfoOnLoad(this, info, savedInputCount, savedSize, config, pendingOverrideValues);
                });
            } else {
                clearWorkflowError();
                debugWarn(`onConfigure: ${config.widgetName} widget not found or empty`, { nodeId: this.id });
            }
        };

        const origOnConnectionsChange = nodeType.prototype.onConnectionsChange;
        nodeType.prototype.onConnectionsChange = function (type, slotIndex, connected, linkInfo) {
            if (origOnConnectionsChange) origOnConnectionsChange.call(this, type, slotIndex, connected, linkInfo);
            if (config?.kind !== "main") return;
            if (type !== LiteGraph.INPUT) return;

            const inp = (this.inputs || [])[slotIndex];
            if (!inp?.name?.startsWith("swf_in_")) return;

            _syncLinkedWidgetState(this);
            app.graph.setDirtyCanvas(true, true);
        };

        if (config?.kind === "main") {
            const origGetExtraMenuOptions = nodeType.prototype.getExtraMenuOptions;
            nodeType.prototype.getExtraMenuOptions = function (canvas, options) {
                if (origGetExtraMenuOptions) origGetExtraMenuOptions.call(this, canvas, options);
                const hasOverrides = (this.widgets || []).some(w => w?.name?.startsWith("swf_override_"));
                if (!hasOverrides) return;
                options.push(null, {
                    content: "Reset inputs to inner defaults",
                    callback: () => _resetOverrideWidgetsToDefaults(this),
                });
            };
        }

        const origOnWidgetChanged = nodeType.prototype.onWidgetChanged;
        nodeType.prototype.onWidgetChanged = function (name, value, oldValue, widget) {
            if (origOnWidgetChanged) origOnWidgetChanged.call(this, name, value, oldValue, widget);
            debugLog("onWidgetChanged: observed widget change", {
                nodeType: nodeData.name,
                nodeId: this.id,
                name,
                value,
                oldValue,
                watchedWidget: config.widgetName,
                widgetType: widget?.type,
            });
            if (config.refreshWidgetNames.includes(name)) {
                const sourceValue = this.widgets?.find(w => w.name === config.widgetName)?.value;
                debugLog(`onWidgetChanged: ${config.widgetName} changed from "${oldValue}" to "${value}"`, {
                    nodeId: this.id,
                    inputs: slotSummary(this.inputs),
                    outputs: slotSummary(this.outputs),
                });
                fetchWorkflowInfo(config, sourceValue, this).then(info => applyWorkflowInfo(this, info, config));
            }
        };

        const origOnAdded = nodeType.prototype.onAdded;
        nodeType.prototype.onAdded = function () {
            if (origOnAdded) origOnAdded.call(this);
            if (config.targetNodeReference) configureTargetSelector(this);
            const widget = this.widgets?.find(w => w.name === config.widgetName);
            const val = widget?.value;
            debugLog(`onAdded: node placed on canvas, ${config.widgetName} =`, val, {
                nodeType: nodeData.name,
                nodeId: this.id,
                widgets: (this.widgets || []).map(w => ({ name: w.name, value: w.value, type: w.type })),
                inputs: slotSummary(this.inputs),
                outputs: slotSummary(this.outputs),
            });
            if (val) {
                fetchWorkflowInfo(config, val, this).then(info => applyWorkflowInfo(this, info, config));
            } else {
                clearWorkflowError();
                debugWarn(`onAdded: ${config.widgetName} widget not found or empty`, { nodeId: this.id });
            }
        };
    },
});
