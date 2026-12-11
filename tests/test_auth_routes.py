from datetime import (
    datetime,
    timezone,
)

from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Response

from app.api.routers import auth
from app.services import auth_service
from app.services.auth_service import (
    AccessNotEnabledError,
    AuthenticatedUser,
    VerificationChallenge,
    VerifiedSession,
)


@pytest.mark.anyio
async def test_request_verification_sends_email_and_sets_browser_cookie(
    monkeypatch,
):
    monkeypatch.setattr(
        auth.settings,
        "auth_frontend_base_url",
        "https://justice-redact.service.justice.gov.uk/",
    )

    challenge = VerificationChallenge(
        verification_id="verification-123",
        email="user@justice.gov.uk",
        email_token="email-secret",
        browser_token="browser-secret",
        expires_at=datetime(
            2026,
            9,
            29,
            23,
            0,
            tzinfo=timezone.utc,
        ),
    )

    monkeypatch.setattr(
        auth,
        "create_verification_challenge",
        lambda email: challenge,
    )

    captured = {}

    def fake_send(
        *,
        email,
        verification_link,
    ):
        captured["email"] = email
        captured["link"] = verification_link

        return "notification-123"

    monkeypatch.setattr(
        auth,
        "send_verification_email",
        fake_send,
    )

    from fastapi import Response

    response = Response()

    result = await auth.request_verification(
        auth.RequestVerificationRequest(email="user@justice.gov.uk"),
        response,
    )

    assert result == {
        "status": ("verification_email_sent"),
    }

    assert captured["email"] == ("user@justice.gov.uk")

    assert captured["link"] == (
        "https://justice-redact.service.justice.gov.uk/"
        "confirm-email#token=email-secret"
    )

    cookie = response.headers["set-cookie"]

    assert auth.settings.auth_verification_cookie_name in cookie

    assert "browser-secret" in cookie
    assert "HttpOnly" in cookie

    assert "expires=Tue, 29 Sep 2026 23:00:00 GMT" in cookie


@pytest.mark.anyio
async def test_verify_rejects_user_without_access(
    monkeypatch,
):
    def reject_access(
        email_token,
        browser_token,
    ):
        raise auth.AccessNotEnabledError

    monkeypatch.setattr(
        auth,
        "verify_email_token",
        reject_access,
    )

    from fastapi import HTTPException
    from fastapi import Response

    with pytest.raises(HTTPException) as exc_info:
        await auth.verify_email(
            auth.VerifyEmailRequest(token="email-secret"),
            Response(),
            browser_token="browser-secret",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "You cannot use Justice Redact yet"


@pytest.mark.anyio
async def test_verify_sets_session_cookie(
    monkeypatch,
):
    verified = VerifiedSession(
        user=AuthenticatedUser(
            user_id="user-123",
            email="user@justice.gov.uk",
        ),
        token="session-secret",
        expires_at=datetime(
            2026,
            10,
            4,
            23,
            0,
            tzinfo=timezone.utc,
        ),
    )

    monkeypatch.setattr(
        auth,
        "verify_email_token",
        lambda email_token, browser_token: (verified),
    )

    from fastapi import Response

    response = Response()

    result = await auth.verify_email(
        auth.VerifyEmailRequest(token="email-secret"),
        response,
        browser_token="browser-secret",
    )

    assert result["userId"] == ("user-123")

    cookie_headers = response.headers.getlist("set-cookie")

    session_cookie = next(
        cookie
        for cookie in cookie_headers
        if auth.settings.auth_session_cookie_name in cookie
    )

    assert "session-secret" in session_cookie
    assert "HttpOnly" in session_cookie
    assert "expires=Sun, 04 Oct 2026 23:00:00 GMT" in session_cookie


@pytest.mark.anyio
async def test_verify_returns_not_recognised_for_unknown_token(
    monkeypatch,
):
    def reject_token(
        email_token,
        browser_token,
    ):
        raise (auth.ConfirmationTokenNotRecognisedError)

    monkeypatch.setattr(
        auth,
        "verify_email_token",
        reject_token,
    )

    from fastapi import HTTPException
    from fastapi import Response

    with pytest.raises(HTTPException) as exc_info:
        await auth.verify_email(
            auth.VerifyEmailRequest(token="invalid"),
            Response(),
            browser_token="browser-secret",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "The confirmation link was not recognised"


@pytest.mark.anyio
async def test_verify_returns_did_not_work_for_browser_failure(
    monkeypatch,
):
    def reject_link(
        email_token,
        browser_token,
    ):
        raise (auth.ConfirmationLinkDidNotWorkError)

    monkeypatch.setattr(
        auth,
        "verify_email_token",
        reject_link,
    )

    from fastapi import HTTPException
    from fastapi import Response

    with pytest.raises(HTTPException) as exc_info:
        await auth.verify_email(
            auth.VerifyEmailRequest(token="email-secret"),
            Response(),
            browser_token=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "The confirmation link did not work"


@pytest.mark.anyio
async def test_me_returns_authenticated_user():
    result = await auth.get_authenticated_session(
        AuthenticatedUser(
            user_id="user-123",
            email=("user@justice.gov.uk"),
        )
    )

    assert result == {
        "userId": "user-123",
        "email": "user@justice.gov.uk",
    }



@pytest.mark.anyio
@pytest.mark.parametrize(
    "email, expected_status, expected_detail",
    [
        (
            "not-in-cohort@justice.gov.uk",
            403,
            "You cannot use Justice Redact yet",
        ),
        (
            "user@example.com",
            400,
            "Enter an approved Justice email address",
        ),
    ],
)
async def test_request_verification_rejection_has_no_side_effects(
    monkeypatch,
    email,
    expected_status,
    expected_detail,
):
    monkeypatch.setattr(
        auth_service.settings,
        "auth_allowed_email_domains",
        "justice.gov.uk",
    )

    lookup = Mock(return_value=None)
    generate_token = Mock()
    persist_verification = Mock()
    send_email = Mock()

    monkeypatch.setattr(
        auth_service,
        "get_access_enabled_user_by_email",
        lookup,
    )
    monkeypatch.setattr(
        auth_service.secrets,
        "token_urlsafe",
        generate_token,
    )
    monkeypatch.setattr(
        auth_service,
        "create_email_verification",
        persist_verification,
    )
    monkeypatch.setattr(
        auth,
        "send_verification_email",
        send_email,
    )

    response = Response()

    with pytest.raises(HTTPException) as exc_info:
        await auth.request_verification(
            auth.RequestVerificationRequest(email=email),
            response,
        )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail == expected_detail

    if expected_status == 403:
        lookup.assert_called_once_with(email)
    else:
        lookup.assert_not_called()

    generate_token.assert_not_called()
    persist_verification.assert_not_called()
    send_email.assert_not_called()

    assert "set-cookie" not in response.headers


@pytest.mark.anyio
async def test_request_verification_database_failure_does_not_send_email(
    monkeypatch,
):
    monkeypatch.setattr(
        auth_service.settings,
        "auth_allowed_email_domains",
        "justice.gov.uk",
    )

    lookup = Mock(
        side_effect=RuntimeError("Database unavailable")
    )
    generate_token = Mock()
    persist_verification = Mock()
    send_email = Mock()

    monkeypatch.setattr(
        auth_service,
        "get_access_enabled_user_by_email",
        lookup,
    )
    monkeypatch.setattr(
        auth_service.secrets,
        "token_urlsafe",
        generate_token,
    )
    monkeypatch.setattr(
        auth_service,
        "create_email_verification",
        persist_verification,
    )
    monkeypatch.setattr(
        auth,
        "send_verification_email",
        send_email,
    )

    response = Response()

    with pytest.raises(
        RuntimeError,
        match="Database unavailable",
    ):
        await auth.request_verification(
            auth.RequestVerificationRequest(
                email="user@justice.gov.uk"
            ),
            response,
        )

    lookup.assert_called_once_with(
        "user@justice.gov.uk"
    )

    generate_token.assert_not_called()
    persist_verification.assert_not_called()
    send_email.assert_not_called()

    assert "set-cookie" not in response.headers
