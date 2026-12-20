"""Validate Review layouts without modifying canonical content."""

from __future__ import annotations

from copy import deepcopy


LAYOUT_VERSION = 1
MAX_HEADING_LEVEL = 5

TEXT_ROLES = {
    "paragraph", "heading", "label", "value", "caption",
}

GROUP_ROLES = {
    "flow", "columns", "column", "row",
    "list", "list_item", "field_group",
}


def _walk(nodes):
    if not isinstance(nodes, list):
        raise ValueError("INVALID_REVIEW_LAYOUT_CHILDREN")

    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("INVALID_REVIEW_LAYOUT_NODE")

        kind = node.get("kind")

        if kind == "group":
            role = node.get("role")
            children = node.get("children")

            if role not in GROUP_ROLES:
                raise ValueError("INVALID_REVIEW_LAYOUT_GROUP")

            if not isinstance(children, list) or not children:
                raise ValueError("EMPTY_REVIEW_LAYOUT_GROUP")

            if not all(isinstance(child, dict) for child in children):
                raise ValueError("INVALID_REVIEW_LAYOUT_CHILD")

            if role == "columns":
                if len(children) < 2 or not all(
                    child.get("kind") == "group"
                    and child.get("role") == "column"
                    for child in children
                ):
                    raise ValueError("INVALID_REVIEW_COLUMNS")

            if role == "list":
                if node.get("listStyle") not in {"ordered", "unordered"}:
                    raise ValueError("INVALID_REVIEW_LIST_STYLE")

                if not all(
                    child.get("kind") == "group"
                    and child.get("role") == "list_item"
                    for child in children
                ):
                    raise ValueError("INVALID_REVIEW_LIST_ITEMS")

            elif "listStyle" in node:
                raise ValueError("UNEXPECTED_REVIEW_LIST_STYLE")

            if role == "field_group":
                if len(children) != 2 or [
                    (child.get("kind"), child.get("role"))
                    for child in children
                ] != [("text", "label"), ("text", "value")]:
                    raise ValueError("INVALID_REVIEW_FIELD_GROUP")

            yield from _walk(children)
            continue

        if kind not in {"text", "table", "image"}:
            raise ValueError("UNSUPPORTED_REVIEW_LAYOUT_NODE")

        if kind == "text":
            role = node.get("role")

            if role not in TEXT_ROLES:
                raise ValueError("INVALID_REVIEW_TEXT_ROLE")

            if role == "heading":
                key = node.get("headingSizeKey")
                level = node.get("headingLevel")

                if type(key) is not int or key < 1:
                    raise ValueError("INVALID_REVIEW_HEADING_KEY")

                if type(level) is not int or not 1 <= level <= 6:
                    raise ValueError("INVALID_REVIEW_HEADING_LEVEL")

            elif "headingLevel" in node or "headingSizeKey" in node:
                raise ValueError("UNEXPECTED_REVIEW_HEADING_METADATA")

        yield node


def _identity(kind, value):
    if not isinstance(value, str) or not value:
        raise ValueError("INVALID_REVIEW_CONTENT_ID")

    return kind, value


def _validate_layout(page, layout):
    if not isinstance(layout, dict):
        raise ValueError("REVIEW_LAYOUT_REQUIRED")

    if (
        type(layout.get("version")) is not int
        or layout["version"] != LAYOUT_VERSION
    ):
        raise ValueError("UNSUPPORTED_REVIEW_LAYOUT_VERSION")

    expected = []

    for kind, collection, identifier in (
        ("text", "textItems", "itemId"),
        ("table", "tables", "tableId"),
        ("image", "images", "imageId"),
    ):
        content = page.get(collection)

        if not isinstance(content, list):
            raise ValueError("INVALID_REVIEW_CONTENT_COLLECTION")

        for item in content:
            if not isinstance(item, dict):
                raise ValueError("INVALID_REVIEW_CONTENT_ITEM")

            expected.append(
                _identity(kind, item.get(identifier))
            )

    if len(expected) != len(set(expected)):
        raise ValueError("DUPLICATE_CANONICAL_REVIEW_CONTENT")

    leaves = list(_walk(layout.get("blocks")))

    identifiers = {
        "text": "itemId",
        "table": "tableId",
        "image": "imageId",
    }

    actual = [
        _identity(
            node["kind"],
            node.get(identifiers[node["kind"]]),
        )
        for node in leaves
    ]

    if len(actual) != len(set(actual)):
        raise ValueError("DUPLICATE_REVIEW_LAYOUT_REFERENCE")

    if set(actual) != set(expected):
        raise ValueError("INCOMPLETE_REVIEW_LAYOUT_COVERAGE")

    return leaves


def collect_heading_size_keys(pages) -> set[int]:
    keys = set()

    for page in pages:
        leaves = _validate_layout(page, page.get("layout"))

        keys.update(
            node["headingSizeKey"]
            for node in leaves
            if node["kind"] == "text"
            and node["role"] == "heading"
        )

    return keys


def build_heading_profile(keys) -> list[int]:
    values = list(keys)

    if any(type(key) is not int or key < 1 for key in values):
        raise ValueError("INVALID_HEADING_PROFILE")

    return sorted(set(values), reverse=True)


def validate_heading_profile(profile) -> list[int]:
    if not isinstance(profile, list):
        raise ValueError("INVALID_HEADING_PROFILE")

    if profile != build_heading_profile(profile):
        raise ValueError("INVALID_HEADING_PROFILE_ORDER")

    return profile


def finalise_review_page_layout(page, profile):
    """Resolve heading levels without changing canonical objects."""

    layout = page.get("layout")

    # Explicit legacy compatibility: old pages have neither
    # a heading profile nor a semantic layout.
    if profile is None and layout is None:
        return page

    if profile is None:
        raise ValueError("REVIEW_HEADING_PROFILE_REQUIRED")

    profile = validate_heading_profile(profile)

    resolved_layout = deepcopy(layout)
    leaves = _validate_layout(page, resolved_layout)

    levels = {
        key: min(index + 1, MAX_HEADING_LEVEL)
        for index, key in enumerate(profile)
    }

    for node in leaves:
        if node["kind"] != "text" or node["role"] != "heading":
            continue

        key = node.pop("headingSizeKey")

        if key not in levels:
            raise ValueError("UNREGISTERED_REVIEW_HEADING_KEY")

        node["headingLevel"] = levels[key]

    return {
        **page,
        "layout": resolved_layout,
    }


def build_review_search_order(page) -> list[dict]:
    """Project verified layout into ordered searchable references."""

    leaves = _validate_layout(
        page,
        page.get("layout"),
    )

    result = []

    for node in leaves:
        if node["kind"] == "text":
            result.append({
                "kind": "text",
                "itemId": node["itemId"],
            })

        elif node["kind"] == "table":
            result.append({
                "kind": "table",
                "tableId": node["tableId"],
            })

    return result


def validate_review_search_order(page):
    if not isinstance(page, dict):
        raise ValueError("INVALID_REVIEW_SEARCH_PAGE")

    order = page.get("searchOrder")

    if not isinstance(order, list):
        raise ValueError("REVIEW_SEARCH_ORDER_REQUIRED")

    expected = []

    for kind, collection, identifier in (
        ("text", "textItems", "itemId"),
        ("table", "tables", "tableId"),
    ):
        content = page.get(collection)

        if not isinstance(content, list):
            raise ValueError("INVALID_REVIEW_SEARCH_CONTENT")

        for item in content:
            if not isinstance(item, dict):
                raise ValueError("INVALID_REVIEW_SEARCH_CONTENT")

            expected.append(
                _identity(kind, item.get(identifier))
            )

    if len(expected) != len(set(expected)):
        raise ValueError("DUPLICATE_REVIEW_SEARCH_CONTENT")

    actual = []

    for reference in order:
        if not isinstance(reference, dict):
            raise ValueError("INVALID_REVIEW_SEARCH_REFERENCE")

        kind = reference.get("kind")

        if kind == "text":
            identifier = "itemId"
        elif kind == "table":
            identifier = "tableId"
        else:
            raise ValueError("INVALID_REVIEW_SEARCH_REFERENCE")

        actual.append(
            _identity(kind, reference.get(identifier))
        )

    if len(actual) != len(set(actual)):
        raise ValueError("DUPLICATE_REVIEW_SEARCH_REFERENCE")

    if set(actual) != set(expected):
        raise ValueError("INCOMPLETE_REVIEW_SEARCH_ORDER")
