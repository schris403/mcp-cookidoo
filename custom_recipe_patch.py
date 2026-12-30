"""
Custom-recipe PATCH sections.

Cookidoo's web editor saves a custom recipe with one PATCH per top-level field
(`{"name": ...}`, `{"ingredients": [...]}`, `{"instructions": [...]}`, …). A PATCH
that mixes fields from more than one section is rejected. cookidoo-api still
builds one payload with every field, so this module splits that payload into
the editor's sections before it is sent.
"""

from collections.abc import Mapping
from typing import Any

# One editor "section" per tuple. Times were historically stored together and
# the editor capture did not include a times save; they are sent as one group.
# Image upload sends image + isImageOwnedByUser together.
PATCH_SECTIONS: tuple[tuple[str, ...], ...] = (
    ("name",),
    ("tools",),
    ("yield",),
    ("prepTime", "cookTime", "totalTime"),
    ("ingredients",),
    ("instructions",),
    ("hints",),
    ("image", "isImageOwnedByUser"),
    ("workStatus",),
    ("recipeMetadata",),
)

MAX_ERROR_BODY = 800


def split_custom_recipe_patch(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Split a full custom-recipe PATCH body into one request per editor section."""
    remaining = dict(payload)
    sections: list[dict[str, Any]] = []
    for keys in PATCH_SECTIONS:
        section = {key: remaining.pop(key) for key in keys if key in remaining}
        if not section:
            continue
        # A null image is how the library says "no photo". Sending it on its own
        # is unnecessary on create and could clear a photo on update.
        if set(section) <= {"image", "isImageOwnedByUser"} and section.get("image") is None:
            continue
        sections.append(section)
    sections.extend({key: remaining[key]} for key in remaining)
    return sections


def section_differs(section: Mapping[str, Any], existing: Mapping[str, Any] | None) -> bool:
    """True when this section is not already stored on the recipe."""
    if not existing:
        return True
    content = existing.get("recipeContent")
    stored = content if isinstance(content, Mapping) else existing
    for key, value in section.items():
        if key == "workStatus":
            current = existing.get("workStatus", stored.get("workStatus"))
        elif key == "yield":
            current = stored.get("yield", stored.get("recipeYield"))
        elif key == "ingredients":
            current = stored.get("ingredients", stored.get("recipeIngredient"))
            current = _ingredient_texts(current)
            value = _ingredient_texts(value)
        elif key == "instructions":
            current = stored.get("instructions", stored.get("recipeInstructions"))
            current = _instruction_view(current)
            value = _instruction_view(value)
        elif key == "hints":
            current = stored.get("hints")
            if isinstance(current, list):
                current = "\n".join(str(item) for item in current)
        elif key == "isImageOwnedByUser":
            current = stored.get("isImageOwnedByUser", stored.get("isImageCopyrightOwned"))
        elif key == "image":
            current = stored.get("image")
            if isinstance(current, str) and isinstance(value, str) and value in current:
                continue
        else:
            current = stored.get(key)
        if current != value:
            return True
    return False


def _ingredient_texts(value: object) -> object:
    if not isinstance(value, list):
        return value
    texts = []
    for item in value:
        if isinstance(item, Mapping):
            texts.append(item.get("text"))
        else:
            texts.append(item)
    return texts


def _instruction_view(value: object) -> object:
    """Compare steps by type, text and annotations; ignore Cookidoo's extra keys."""
    if not isinstance(value, list):
        return value
    viewed = []
    for item in value:
        if isinstance(item, str):
            viewed.append({"type": "STEP", "text": item})
            continue
        if not isinstance(item, Mapping):
            viewed.append(item)
            continue
        step = {"type": item.get("type", "STEP"), "text": item.get("text")}
        if item.get("annotations"):
            step["annotations"] = item.get("annotations")
        viewed.append(step)
    return viewed


def merge_patched_section(existing: dict[str, Any], section: Mapping[str, Any]) -> dict[str, Any]:
    """Apply a successful section PATCH to the in-memory copy of the stored recipe."""
    merged = dict(existing)
    content = dict(merged.get("recipeContent") or {})
    for key, value in section.items():
        if key == "workStatus":
            merged["workStatus"] = value
        else:
            content[key] = value
    merged["recipeContent"] = content
    return merged


def format_http_error(operation: str, status: int, body: str) -> str:
    """A failed Cookidoo response, with a bounded body and no request headers."""
    snippet = " ".join(body.split())
    if len(snippet) > MAX_ERROR_BODY:
        snippet = snippet[:MAX_ERROR_BODY] + "…"
    if snippet:
        return f"{operation} failed: HTTP {status}: {snippet}"
    return f"{operation} failed: HTTP {status}"
