"""Registered history projection capabilities, consumed by offline compilers."""

HISTORY_MATERIAL_CAPABILITIES = {
    "gemini_native": ("fileData", "inlineData"),
    "gemini_interactions": ("fileData", "inlineData"),
    "responses": ("input_file", "input_image", "input_text"),
}

COMPOSITE_SEQUENCE_CAPABILITIES = {
    "gemini_native": ("text", "image"),
    "gemini_interactions": ("text", "image"),
    "responses": ("text", "image"),
    "claude_messages": ("text", "image"),
    "chat_completions": ("text", "image"),
    "moonshot_chat": ("text", "image"),
}
SUPPORTED_PLACEMENT_CONTRACT_VERSIONS = ("material-placement/2", "material-placement/3")


def history_material_capability(protocol):
    kinds = HISTORY_MATERIAL_CAPABILITIES.get(protocol)
    return ({"supports_native_history_material_reuse": True,
             "history_material_part_kinds": list(kinds)} if kinds else {})


def composite_sequence_capability(protocol):
    kinds = COMPOSITE_SEQUENCE_CAPABILITIES.get(str(protocol or "").strip().lower())
    if not kinds:
        return {}
    return {
        "supports_composite_multimodal_sequence": True,
        "supported_material_placement_versions": list(SUPPORTED_PLACEMENT_CONTRACT_VERSIONS),
        "composite_interleaved_part_kinds": list(kinds),
    }


def validate_history_capability(profile):
    enabled = profile.get("supports_native_history_material_reuse", False)
    kinds = profile.get("history_material_part_kinds") or []
    registered = HISTORY_MATERIAL_CAPABILITIES.get(profile.get("protocol"))
    if type(enabled) is not bool or (enabled and (not registered or tuple(kinds) != registered)) or (not enabled and kinds):
        raise ValueError("Native history material reuse requires a registered occurrence projection")


def validate_composite_capability(profile):
    enabled = profile.get("supports_composite_multimodal_sequence", False)
    versions = tuple(profile.get("supported_material_placement_versions") or ("material-placement/2",))
    kinds = tuple(profile.get("composite_interleaved_part_kinds") or ())
    protocol = str(profile.get("protocol") or "").strip().lower()
    registered = COMPOSITE_SEQUENCE_CAPABILITIES.get(protocol)
    if type(enabled) is not bool:
        raise ValueError("Composite multimodal sequence support flag must be a boolean")
    if enabled:
        from app.protocol_adapters.factory import IMPLEMENTED_PROTOCOLS

        if protocol not in IMPLEMENTED_PROTOCOLS:
            raise ValueError(f"Composite multimodal sequence requires an implemented protocol adapter: {protocol}")
        if not registered or kinds != registered:
            raise ValueError("Composite multimodal sequence requires a registered interleaved Part projection")
        if "material-placement/3" not in versions:
            raise ValueError("Composite multimodal sequence requires material-placement/3 certification")
    elif kinds:
        raise ValueError("Disabled composite multimodal sequence cannot declare interleaved Part kinds")
