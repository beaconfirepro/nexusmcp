"""Helm client: keys added in Nexus Accounts call the Public API, not the web app."""
import asyncio

import pytest

from src.errors import ProviderError
from src.providers import base
from src.providers.helm import HelmClient, api_base_url


def test_api_base_url_adds_the_api_path_once():
    assert api_base_url("https://helm.beaconfire.co") == "https://helm.beaconfire.co/api/v1"
    assert api_base_url("https://helm.beaconfire.co/") == "https://helm.beaconfire.co/api/v1"
    assert api_base_url("https://helm.beaconfire.co/api/v1") == "https://helm.beaconfire.co/api/v1"
    assert api_base_url("https://helm.beaconfire.co/api/v1/") == "https://helm.beaconfire.co/api/v1"


def test_added_key_with_a_stored_deploy_calls_the_api():
    # finish_add_helm_key stores base_url as the bare deploy address.
    main = HelmClient("helm_main", "https://dev.takesthehelm.com/api/v1")
    added = main.with_key("helm_prod", "https://helm.beaconfire.co")
    assert added.base_url == "https://helm.beaconfire.co/api/v1"
    # A key with no stored deploy stays on the server's own deploy.
    assert main.with_key("helm_other").base_url == "https://dev.takesthehelm.com/api/v1"


def _run_with_answer(monkeypatch, answer):
    async def fake_request(self, method, path, **kwargs):
        return answer
    monkeypatch.setattr(base.BaseProviderClient, "request", fake_request)
    return asyncio.run(HelmClient("helm_x", "https://helm.beaconfire.co").ping())


def test_html_answer_is_an_error(monkeypatch):
    with pytest.raises(ProviderError) as e:
        _run_with_answer(monkeypatch, "<!doctype html>\n<html lang='en'><head><title>Helm</title>")
    assert "web page instead of API JSON" in str(e.value)


def test_json_answer_passes_through(monkeypatch):
    assert _run_with_answer(monkeypatch, {"keyName": "x"}) == {"keyName": "x"}
