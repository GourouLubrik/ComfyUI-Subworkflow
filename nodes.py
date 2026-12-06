"""
Subworkflow boundary nodes: transparent passthrough nodes with MatchType.
"""
from comfy_api.latest import io


def _is_link(value):
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and isinstance(value[1], (int, float))
    )


def _has_linked_value_input(prompt, unique_id):
    if prompt is None or unique_id is None:
        return False

    node = prompt.get(str(unique_id)) or prompt.get(unique_id)
    if not isinstance(node, dict):
        return False

    inputs = node.get("inputs") or {}
    return _is_link(inputs.get("value"))


def _slot_order_input():
    return io.Int.Input(
        "order",
        default=0,
        min=-999999,
        max=999999,
        optional=True,
        control_after_generate=False,
        tooltip=(
            "Controls the display order of this slot on the outer Subworkflow node "
            "(ascending; ties fall back to node ID)."
        ),
    )


class SubworkflowInput(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        tpl = io.MatchType.Template("T")
        return io.Schema(
            node_id="SWF_SubworkflowInput",
            display_name="Subworkflow Input",
            category="Subworkflow",
            description=(
                "Marks an input boundary for a reusable workflow. "
                "The type is inferred from whatever connects to the output."
            ),
            inputs=[
                io.MatchType.Input("value", template=tpl, optional=True),
                io.String.Input("slot_name", default="input"),
                _slot_order_input(),
            ],
            hidden=[
                io.Hidden.prompt,
                io.Hidden.unique_id,
            ],
            outputs=[
                io.MatchType.Output(template=tpl, display_name="value"),
            ],
        )

    @classmethod
    def execute(cls, value=None, slot_name="input", order=0):
        if not _has_linked_value_input(cls.hidden.prompt, cls.hidden.unique_id):
            raise ValueError(
                "Subworkflow Input must have its value input linked when executed directly. "
                "It is only allowed to be unlinked when used inside a Subworkflow node."
            )
        return io.NodeOutput(value)


class SubworkflowOutput(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        tpl = io.MatchType.Template("T")
        return io.Schema(
            node_id="SWF_SubworkflowOutput",
            display_name="Subworkflow Output",
            category="Subworkflow",
            description=(
                "Marks an output boundary for a reusable workflow. "
                "The type is inferred from whatever connects to the input."
            ),
            inputs=[
                io.MatchType.Input("value", template=tpl),
                io.String.Input("slot_name", default="output"),
                _slot_order_input(),
            ],
            outputs=[
                io.MatchType.Output(template=tpl, display_name="value"),
            ],
        )

    @classmethod
    def execute(cls, value, slot_name="output", order=0):
        return io.NodeOutput(value)


class SubworkflowModifier(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        tpl = io.MatchType.Template("T")
        return io.Schema(
            node_id="SWF_SubworkflowModifier",
            display_name="Subworkflow Modifier",
            category="Subworkflow",
            description=(
                "Marks a modifier boundary for a reusable workflow. "
                "Inside a Subworkflow, its output reads the outer slot value and "
                "its input publishes the modified value back out on the same slot."
            ),
            inputs=[
                io.MatchType.Input("value", template=tpl, optional=True),
                io.String.Input("slot_name", default="modifier"),
                _slot_order_input(),
            ],
            hidden=[
                io.Hidden.prompt,
                io.Hidden.unique_id,
            ],
            outputs=[
                io.MatchType.Output(template=tpl, display_name="value"),
            ],
        )

    @classmethod
    def execute(cls, value=None, slot_name="modifier", order=0):
        if not _has_linked_value_input(cls.hidden.prompt, cls.hidden.unique_id):
            raise ValueError(
                "Subworkflow Modifier must have its value input linked when executed directly. "
                "It is only allowed to be unlinked when used inside a Subworkflow node."
            )
        return io.NodeOutput(value)


class SubworkflowOutputCollector(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="SWF_SubworkflowOutputCollector",
            display_name="Subworkflow Output Collector",
            category="Subworkflow",
            description=(
                "Internal helper node that packages an inner output slot's "
                "resolved ComfyUI list so subgraph expansion preserves "
                "list outputs across slots."
            ),
            inputs=[
                io.AnyType.Input("value", optional=True),
            ],
            outputs=[
                io.AnyType.Output(display_name="value", is_output_list=False),
            ],
            is_input_list=True,
            is_dev_only=True,
        )

    @classmethod
    def validate_inputs(cls, **kwargs):
        return True

    @classmethod
    def execute(cls, value=None):
        if value is None:
            return io.NodeOutput([])
        return io.NodeOutput(list(value))
