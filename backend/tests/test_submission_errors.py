import pytest

from dropgrid.services.workflow import safe_result


@pytest.mark.parametrize(
    "code",
    [
        "photo_upload_invalid_response",
        "published_audio_unverified",
        "photo_upload_retry",
        "send_preflight_failed",
        "suggestion_access_denied",
        "community_join_failed",
        "wall_post_outcome_unknown",
        "suggestion_readback_exhausted",
        "vk_error_15",
        "vk_rejected_214",
        "15",
    ],
)
def test_known_errors_never_expose_stored_upstream_messages(code):
    safe_code, message = safe_result(code, "access_token=private-upstream-secret")
    assert safe_code == code and message
    assert "private-upstream-secret" not in message


@pytest.mark.parametrize(
    "code", ["unknown-secret-code", "vk_error_15?token=private", "vk_rejected_9999999"]
)
def test_untrusted_error_codes_remain_redacted(code):
    safe_code, message = safe_result(code, "private-upstream-secret")
    assert safe_code == "ERROR"
    assert "private-upstream-secret" not in message and code not in message
