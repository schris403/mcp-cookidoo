"""Custom-recipe saves follow the editor: one PATCH section at a time."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cookidoo_api import CookidooRequestException
from cookidoo_api.helpers import cookidoo_custom_recipe_from_json
from yarl import URL

import cookidoo_service
from cookidoo_service import CookidooService, CookidooSettings
from custom_recipe_patch import (
    format_http_error,
    merge_patched_section,
    section_differs,
    split_custom_recipe_patch,
)
from schemas import CustomRecipe
from security import tool_error

RECIPE = CustomRecipe(
    name="Soup",
    ingredients=["1 onion"],
    steps=["Chop."],
    servings=2,
    prep_time=10,
    total_time=20,
    hints=["Serve hot."],
)

FULL_PAYLOAD = {
    "name": "Soup",
    "image": None,
    "isImageOwnedByUser": False,
    "tools": ["TM6"],
    "yield": {"value": 2, "unitText": "portion"},
    "prepTime": 600,
    "cookTime": 600,
    "totalTime": 1200,
    "ingredients": [{"type": "INGREDIENT", "text": "1 onion"}],
    "instructions": [{"type": "STEP", "text": "Chop."}],
    "hints": "Serve hot.",
    "workStatus": "PRIVATE",
    "recipeMetadata": {"requiresAnnotationsCheck": False},
}

STORED = {
    "recipeId": "01ABC",
    "workStatus": "PRIVATE",
    "recipeContent": {
        "name": "Soup",
        "image": None,
        "ingredients": [{"type": "INGREDIENT", "text": "1 onion"}],
        "instructions": [{"type": "STEP", "text": "Chop.", "annotations": []}],
        "tools": ["TM6"],
        "yield": {"value": 2, "unitText": "portion"},
        "prepTime": 600,
        "cookTime": 600,
        "totalTime": 1200,
        "hints": "Serve hot.",
        "recipeMetadata": {"requiresAnnotationsCheck": False},
        "isImageOwnedByUser": False,
    },
}


class FakeResponse:
    def __init__(self, status: int, body: str = "{}"):
        self.status = status
        self._body = body

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, replies: list[FakeResponse] | None = None):
        self.replies = list(replies or [])
        self.patches: list[dict] = []

    def patch(self, url, **kwargs):
        self.patches.append({"url": str(url), "json": kwargs["json"], "headers": kwargs["headers"]})
        if self.replies:
            return self.replies.pop(0)
        return FakeResponse(200, json.dumps(STORED))


def _api(stored=None):
    stored = stored or STORED
    parsed = cookidoo_custom_recipe_from_json(stored)
    return SimpleNamespace(
        localization=SimpleNamespace(
            country_code="us",
            language="en-US",
            url="https://cookidoo.thermomix.com/foundation/en-US",
        ),
        api_endpoint=URL("https://cookidoo.thermomix.com"),
        _api_headers={"Authorization": "Bearer test-token", "ACCEPT": "application/json"},
        _ensure_endpoints=AsyncMock(),
        _ensure_token=AsyncMock(),
        _path=lambda name: {
            "customer-recipes:recipe-create": "created-recipes/{language}",
            "customer-recipes:recipe-details": "created-recipes/{language}/{id}",
        }[name],
        _request_json=AsyncMock(
            side_effect=lambda method, url, operation, **kwargs: (
                {"recipeId": "01ABC"} if method == "post" else stored
            )
        ),
        get_custom_recipe=AsyncMock(return_value=parsed),
        _patch_custom_recipe=AsyncMock(),
    )


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(cookidoo_service, "CREATE_SETTLE_S", 0)
    monkeypatch.setattr(cookidoo_service, "CREATE_PATCH_RETRY_S", 0)
    service = CookidooService(
        CookidooSettings(email="a@b.c", password="x", country="us", language="en-US")
    )
    service._session = FakeSession()
    api = _api()
    monkeypatch.setattr(service, "client", AsyncMock(return_value=api))
    service._test_api = api
    return service


def test_split_never_mixes_editor_sections():
    sections = split_custom_recipe_patch(FULL_PAYLOAD)
    assert sections == [
        {"name": "Soup"},
        {"tools": ["TM6"]},
        {"yield": {"value": 2, "unitText": "portion"}},
        {"prepTime": 600, "cookTime": 600, "totalTime": 1200},
        {"ingredients": [{"type": "INGREDIENT", "text": "1 onion"}]},
        {"instructions": [{"type": "STEP", "text": "Chop."}]},
        {"hints": "Serve hot."},
        {"workStatus": "PRIVATE"},
        {"recipeMetadata": {"requiresAnnotationsCheck": False}},
    ]
    assert all(
        len(section) == 1 or set(section) <= {"prepTime", "cookTime", "totalTime"}
        for section in sections
    )


def test_split_keeps_image_fields_together_and_unknown_keys():
    sections = split_custom_recipe_patch(
        {"image": "prod/img/customer-recipe/abc.jpg", "isImageOwnedByUser": True, "extra": 1}
    )
    assert sections == [
        {"image": "prod/img/customer-recipe/abc.jpg", "isImageOwnedByUser": True},
        {"extra": 1},
    ]


def test_unchanged_sections_are_skipped():
    assert not section_differs({"name": "Soup"}, STORED)
    assert section_differs({"name": "Stew"}, STORED)
    assert not section_differs({"instructions": [{"type": "STEP", "text": "Chop."}]}, STORED)
    merged = merge_patched_section(STORED, {"name": "Stew"})
    assert merged["recipeContent"]["name"] == "Stew"
    assert STORED["recipeContent"]["name"] == "Soup"


def test_http_error_includes_status_and_body():
    text = format_http_error(
        "Update custom recipe",
        400,
        '{"statusCode":400,"message":"Sorry, a problem has occurred."}',
    )
    assert "HTTP 400" in text
    assert "Sorry, a problem has occurred." in text


async def test_update_patches_one_section_at_a_time(svc):
    svc._test_api.get_custom_recipe.return_value = cookidoo_custom_recipe_from_json(
        {
            **STORED,
            "recipeContent": {**STORED["recipeContent"], "name": "Old", "hints": ""},
        }
    )
    svc._session = FakeSession()
    # First GET for skip-unchanged sees the old stored recipe
    old = {
        **STORED,
        "recipeContent": {**STORED["recipeContent"], "name": "Old", "hints": ""},
    }
    svc._test_api._request_json = AsyncMock(return_value=old)

    await svc.update_custom_recipe("01ABC", RECIPE)

    bodies = [patch["json"] for patch in svc._session.patches]
    assert bodies[0] == {"name": "Soup"}
    assert {"hints": "Serve hot."} in bodies
    assert all(
        set(body)
        <= {
            "name",
            "tools",
            "yield",
            "prepTime",
            "cookTime",
            "totalTime",
            "ingredients",
            "instructions",
            "hints",
            "image",
            "isImageOwnedByUser",
            "workStatus",
            "recipeMetadata",
        }
        for body in bodies
    )
    mixed = [body for body in bodies if "name" in body and "ingredients" in body]
    assert mixed == []
    assert all(
        patch["url"] == "https://cookidoo.thermomix.com/created-recipes/en-US/01ABC"
        for patch in svc._session.patches
    )
    assert svc._session.patches[0]["headers"]["CONTENT-TYPE"] == "application/json"
    assert svc._session.patches[0]["headers"]["ACCEPT"] == "application/json"


async def test_create_posts_stub_then_section_patches(svc):
    stub = {
        "recipeId": "01ABC",
        "workStatus": "PRIVATE",
        "recipeContent": {
            "name": "Soup",
            "ingredients": [],
            "instructions": [],
            "tools": ["TM6"],
            "yield": {"value": 4, "unitText": "portion"},
        },
    }
    svc._test_api._request_json = AsyncMock(
        side_effect=lambda method, url, operation, **kwargs: (
            {"recipeId": "01ABC"} if method == "post" else stub
        )
    )
    created = await svc.create_custom_recipe(RECIPE, "TM7")
    assert created.name == "Soup"
    post = svc._test_api._request_json.await_args_list[0]
    assert post.args[0] == "post"
    assert post.kwargs["json"] == {"recipeName": "Soup"}
    bodies = [patch["json"] for patch in svc._session.patches]
    assert {"tools": ["TM7"]} in bodies
    assert {"ingredients": [{"type": "INGREDIENT", "text": "1 onion"}]} in bodies
    assert {"name": "Soup"} not in bodies  # stub already has the name
    assert all("name" not in body or len(body) == 1 for body in bodies)


async def test_failed_patch_surfaces_status_and_body(svc):
    svc._session = FakeSession(
        [FakeResponse(400, '{"statusCode":400,"message":"Sorry, a problem has occurred."}')]
    )
    svc._test_api._request_json = AsyncMock(return_value=None)
    with pytest.raises(CookidooRequestException, match="HTTP 400") as caught:
        await svc.update_custom_recipe("01ABC", RECIPE)
    assert "Sorry, a problem has occurred." in str(caught.value)
    message = str(tool_error("Update failed", caught.value))
    assert "HTTP 400" in message
    assert "Sorry, a problem has occurred." in message


async def test_wrapped_patch_is_sectioned(svc):
    api = svc._test_api
    svc._install_sectioned_patch(api)
    svc._install_sectioned_patch(api)  # second call is a no-op
    svc._test_api._request_json = AsyncMock(return_value=STORED)
    await api._patch_custom_recipe(
        "01ABC",
        {"image": "prod/img/customer-recipe/abc.jpg", "isImageOwnedByUser": True},
        "set custom recipe image",
    )
    assert [patch["json"] for patch in svc._session.patches] == [
        {"image": "prod/img/customer-recipe/abc.jpg", "isImageOwnedByUser": True}
    ]


async def test_patch_401_is_an_auth_error(svc):
    svc._session = FakeSession([FakeResponse(401, "unauthorized")])
    svc._test_api._request_json = AsyncMock(return_value=None)
    with pytest.raises(Exception, match="authorization"):
        await svc.update_custom_recipe("01ABC", RECIPE)


async def test_create_retries_a_fresh_stub_400(svc):
    stub = {
        "recipeId": "01ABC",
        "recipeContent": {"name": "Soup", "ingredients": [], "instructions": [], "tools": ["TM6"]},
    }
    svc._test_api._request_json = AsyncMock(
        side_effect=lambda method, url, operation, **kwargs: (
            {"recipeId": "01ABC"} if method == "post" else stub
        )
    )
    svc._session = FakeSession(
        [FakeResponse(400, "not ready"), FakeResponse(200, "{}")] + [FakeResponse(200, "{}")] * 20
    )
    await svc.create_custom_recipe(RECIPE, "TM6")
    assert svc._session.patches[0]["json"] == svc._session.patches[1]["json"]
