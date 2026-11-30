"""GET recordings/capabilities: what this deployment does with a recording."""
import pytest
from django.test import override_settings

pytestmark = pytest.mark.django_db

URL = "/recordings/api/v1/recordings/capabilities"


def test_summaries_follow_summarize_enabled(api_client, user):
    api_client.force_authenticate(user=user)
    assert api_client.get(URL).json() == {"summaries": True}
    with override_settings(STAPEL_RECORDINGS={"SUMMARIZE_ENABLED": False}):
        assert api_client.get(URL).json() == {"summaries": False}


def test_a_guest_is_refused(api_client):
    assert api_client.get(URL).status_code in (401, 403)
