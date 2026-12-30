"""Saving custom recipes: one PATCH per editor section, and new recipes that aren't ready yet."""

from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientResponseError, RequestInfo
from cookidoo_api import Cookidoo, CookidooRequestException
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

import cookidoo_service
from cookidoo_service import PATCH_SECTIONS, SectionedCookidoo, http_failure, patch_parts
from security import tool_error


def payload(image=None):
    return Cookidoo._build_custom_recipe_payload(
        name="Soup",
        ingredients=["1 onion"],
        steps=["Chop."],
        servings=4,
        active_time=600,
        total_time=1800,
        hints=["Hot"],
        machine_types=["TM6"],
        unit_text="portion",
        image=image,
        image_owned_by_user=image is not None,
        work_status="PRIVATE",
        requires_annotations_check=False,
    )


def refused(status):
    error = CookidooRequestException("Update custom recipe failed due to request exception.")
    error.__cause__ = ClientResponseError(None, (), status=status)  # type: ignore[arg-type]
    return error


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(cookidoo_service, "NEW_RECIPE_DELAYS", (0, 0, 0))
    return SectionedCookidoo.__new__(SectionedCookidoo)


def test_payload_is_split_into_sections_without_losing_fields():
    full = {**payload("prod/img/customer-recipe/abc.jpg"), "newField": 1}
    parts = patch_parts(full)
    assert [tuple(p) for p in parts] == [*PATCH_SECTIONS, ("newField",)]
    assert {k: v for p in parts for k, v in p.items()} == full


def test_no_image_is_not_sent():
    assert not any("image" in p for p in patch_parts(payload()))


async def test_existing_recipe_update_sends_each_section_once(client):
    """An existing recipe that already accepts edits is not retried or rewritten."""
    with patch.object(Cookidoo, "_patch_custom_recipe", AsyncMock()) as send:
        parts = patch_parts(payload())
        await client._patch_custom_recipe("01ABC", payload(), "update custom recipe")
    assert [c.args[1] for c in send.await_args_list] == parts
    assert send.await_count == len(parts)


async def test_new_recipe_is_retried_until_it_can_be_edited(client):
    with patch.object(Cookidoo, "_patch_custom_recipe", AsyncMock()) as send:
        parts = patch_parts(payload())
        send.side_effect = [refused(400), refused(400), *[None] * len(parts)]
        await client._patch_custom_recipe("01ABC", payload(), "update")
    assert [c.args[1] for c in send.await_args_list] == [parts[0], parts[0], *parts]


@pytest.mark.parametrize(
    "outcomes, calls",
    [
        ([refused(400)] * 4, 4),  # never becomes ready
        ([None, refused(400)], 2),  # the content is refused: not retried
        ([refused(429)], 1),  # rate limited: more requests only make it worse
    ],
)
async def test_other_refusals_are_raised(client, outcomes, calls):
    with patch.object(Cookidoo, "_patch_custom_recipe", AsyncMock(side_effect=outcomes)) as send:
        with pytest.raises(CookidooRequestException):
            await client._patch_custom_recipe("01ABC", payload(), "update")
    assert send.await_count == calls


class _Response:
    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body
        url = URL("https://cookidoo.thermomix.com/created-recipes/en-US/01ABC")
        self.request_info = RequestInfo(url, "PATCH", CIMultiDictProxy(CIMultiDict()), url)
        self.history = ()
        self.headers = {}

    async def text(self):
        return self._body

    def raise_for_status(self):
        raise ClientResponseError(
            self.request_info, self.history, status=self.status, message="Bad Request"
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, response: _Response):
        self.response = response

    def request(self, *args, **kwargs):
        return self.response


async def test_failed_request_keeps_status_and_body():
    client = SectionedCookidoo.__new__(SectionedCookidoo)
    client._session = _Session(
        _Response(400, '{"statusCode":400,"message":"Sorry, a problem has occurred."}')
    )
    client._api_headers = {"ACCEPT": "application/json"}
    client._ensure_token = AsyncMock()
    with pytest.raises(CookidooRequestException, match="HTTP 400") as caught:
        await client._request_json(
            "patch",
            URL("https://cookidoo.thermomix.com/created-recipes/en-US/01ABC"),
            "update custom recipe",
            json={"name": "Soup", "hints": "Hot"},
        )
    assert "Sorry, a problem has occurred." in str(caught.value)
    assert getattr(caught.value.__cause__, "status", None) == 400
    message = str(tool_error("Update failed", caught.value))
    assert "HTTP 400" in message
    assert "Sorry, a problem has occurred." in message


def test_http_failure_truncates_and_flattens_the_body():
    text = http_failure("update custom recipe", 400, "line1\n" + ("x" * 900))
    assert text.startswith("Update custom recipe failed: HTTP 400: line1 ")
    assert text.endswith("…")
