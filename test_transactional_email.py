"""Unit tests for SafeBite Transactional Email Service.

Tests cover:
1. OTP email contains code and no marketing text
2. Welcome email uses display name and never auto-generated usernames
3. No Render URL appears in any email
4. Rate limits trigger per address, per IP, and daily cap
5. 4xx errors are not retried
6. 5xx errors are retried with exponential backoff
7. Secrets and OTPs never appear in log output
"""

import io
import logging
from unittest.mock import MagicMock, patch
import pytest
import requests

from email_service import (
    BrevoEmailProvider,
    ConsoleEmailProvider,
    EmailProvider,
    EmailRateLimiter,
    ResendEmailProvider,
    _http_post_with_retry,
    clean_display_name,
    get_verification_email_html,
    get_verification_email_text,
    get_welcome_email_html,
    get_welcome_email_text,
    get_subscription_congrats_email_html,
    get_subscription_congrats_email_text,
    send_verification_email,
    send_welcome_email,
    send_subscription_congrats_email,
)


class MockRecordingProvider(EmailProvider):
    """Mock email provider to record sent payloads in tests."""

    def __init__(self):
        self.sent_messages = []

    def send(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        plain_text: str,
        from_header: str = "SafeBite <noreply@safebita.me>",
        reply_to: str = "support@safebita.me",
    ):
        self.sent_messages.append({
            "to": to_email,
            "subject": subject,
            "html": html_content,
            "text": plain_text,
            "from": from_header,
            "reply_to": reply_to,
        })
        return True, "mock-msg-12345"


# -----------------------------------------------------------------------------
# Test 1: OTP Email Content & Absence of Marketing
# -----------------------------------------------------------------------------
def test_otp_email_contains_code_and_no_marketing():
    mock_provider = MockRecordingProvider()
    code = "729481"
    ok, err = send_verification_email("user@example.com", code=code, provider=mock_provider)

    assert ok is True
    assert err is None
    assert len(mock_provider.sent_messages) == 1

    msg = mock_provider.sent_messages[0]
    assert msg["subject"] == f"Your SafeBite code: {code}"

    # Verify plain text contents
    assert code in msg["text"]
    assert "This code expires in 10 minutes." in msg["text"]
    assert "If you didn't ask for this, you can ignore this email." in msg["text"]
    assert "support@safebita.me" in msg["text"]

    # Verify HTML contents
    assert code in msg["html"]
    assert "expires in 10 minutes" in msg["html"]
    assert "support@safebita.me" in msg["html"]

    # Verify absence of marketing text, feature lists, and promotional buttons
    prohibited_marketing_words = [
        "free trial", "discount", "special offer", "features", "upgrade now",
        "pricing", "unlimited access", "sale", "coupon", "marketing"
    ]
    for word in prohibited_marketing_words:
        assert word not in msg["text"].lower()
        assert word not in msg["html"].lower()


# -----------------------------------------------------------------------------
# Test 2: Welcome Email Display Name vs Generated Username
# -----------------------------------------------------------------------------
def test_welcome_email_display_name_and_never_generated_username():
    mock_provider = MockRecordingProvider()

    # Case A: Real display name
    ok, _ = send_welcome_email("user1@example.com", username="Rupal Sharma", provider=mock_provider)
    assert ok is True
    msg1 = mock_provider.sent_messages[0]
    assert "Rupal Sharma" in msg1["text"]
    assert "Rupal Sharma" in msg1["html"]

    # Case B: Auto-generated username pattern 'Nemi34913'
    mock_provider.sent_messages.clear()
    ok, _ = send_welcome_email("user2@example.com", username="Nemi34913", provider=mock_provider)
    assert ok is True
    msg2 = mock_provider.sent_messages[0]
    assert "Nemi34913" not in msg2["text"]
    assert "Nemi34913" not in msg2["html"]
    assert "Hi there" in msg2["text"]
    assert "Hi there" in msg2["html"]

    # Case C: Other generated/default usernames ('user123', 'guest', 'demo_user')
    for bad_name in ["user123", "guest", "demo_user", "HealthExplorer4829"]:
        assert clean_display_name(bad_name) is None


# -----------------------------------------------------------------------------
# Test 3: No Render URL Appears in Any Email
# -----------------------------------------------------------------------------
def test_no_render_url_appears_in_any_email():
    otp_text = get_verification_email_text("123456")
    otp_html = get_verification_email_html("123456")
    welcome_text_en = get_welcome_email_text("Rupal", language="en")
    welcome_html_en = get_welcome_email_html("Rupal", language="en")
    welcome_text_hi = get_welcome_email_text("रूपल", language="hi")
    welcome_html_hi = get_welcome_email_html("रूपल", language="hi")

    all_templates = [
        otp_text, otp_html,
        welcome_text_en, welcome_html_en,
        welcome_text_hi, welcome_html_hi,
    ]

    for template in all_templates:
        assert "onrender.com" not in template.lower(), "Render domain found in email template!"
        assert "safebite" in template.lower()

    # Verify custom domain safebita.me is used
    assert "https://safebita.me" in welcome_text_en
    assert "https://safebita.me" in welcome_html_en
    assert "https://safebita.me/privacy.html" in welcome_text_en
    assert "https://safebita.me/terms.html" in welcome_text_en


# -----------------------------------------------------------------------------
# Test 4: Rate Limiting (Address 3/hr, IP 10/hr, Global Daily Cap)
# -----------------------------------------------------------------------------
def test_rate_limits_trigger_address_ip_and_daily_cap():
    limiter = EmailRateLimiter(daily_cap=15)

    # 1. Address rate limit: 3 per hour
    test_addr = "ratetest@example.com"
    allowed1, _ = limiter.check_and_record(test_addr, ip="192.168.1.1")
    allowed2, _ = limiter.check_and_record(test_addr, ip="192.168.1.1")
    allowed3, _ = limiter.check_and_record(test_addr, ip="192.168.1.1")
    allowed4, err4 = limiter.check_and_record(test_addr, ip="192.168.1.1")

    assert allowed1 is True
    assert allowed2 is True
    assert allowed3 is True
    assert allowed4 is False
    assert err4 is not None

    # 2. IP rate limit: 10 per hour
    test_ip = "10.0.0.99"
    ip_limiter = EmailRateLimiter(daily_cap=100)
    for i in range(10):
        allowed, _ = ip_limiter.check_and_record(f"unique_user_{i}@example.com", ip=test_ip)
        assert allowed is True

    # 11th dispatch from same IP must be blocked
    blocked_ip, ip_err = ip_limiter.check_and_record("unique_user_11@example.com", ip=test_ip)
    assert blocked_ip is False
    assert ip_err is not None

    # 3. Global Daily Cap
    cap_limiter = EmailRateLimiter(daily_cap=3)
    c1, _ = cap_limiter.check_and_record("c1@example.com")
    c2, _ = cap_limiter.check_and_record("c2@example.com")
    c3, _ = cap_limiter.check_and_record("c3@example.com")
    c4, cap_err = cap_limiter.check_and_record("c4@example.com")

    assert c1 is True
    assert c2 is True
    assert c3 is True
    assert c4 is False
    assert cap_err is not None


# -----------------------------------------------------------------------------
# Test 5: 4xx Client Errors Are Not Retried
# -----------------------------------------------------------------------------
def test_4xx_errors_are_not_retried():
    mock_resp_401 = requests.Response()
    mock_resp_401.status_code = 401
    mock_resp_401._content = b'{"message": "Invalid API key"}'

    with patch("requests.post", return_value=mock_resp_401) as mock_post:
        resp = _http_post_with_retry(
            url="https://api.brevo.com/v3/smtp/email",
            headers={"api-key": "bad-key"},
            json_payload={"subject": "Test"},
            max_retries=3,
        )

        assert resp is not None
        assert resp.status_code == 401
        # Crucial check: Exactly 1 call, zero retries on 4xx
        assert mock_post.call_count == 1


# -----------------------------------------------------------------------------
# Test 6: 5xx Server Errors Are Retried with Exponential Backoff
# -----------------------------------------------------------------------------
def test_5xx_errors_are_retried_with_backoff():
    mock_resp_500 = requests.Response()
    mock_resp_500.status_code = 500

    mock_resp_200 = requests.Response()
    mock_resp_200.status_code = 200
    mock_resp_200._content = b'{"messageId": "msg-recovered-ok"}'

    # First two attempts fail with 500, third attempt succeeds with 200
    with patch("requests.post", side_effect=[mock_resp_500, mock_resp_500, mock_resp_200]) as mock_post:
        with patch("time.sleep") as mock_sleep:
            resp = _http_post_with_retry(
                url="https://api.brevo.com/v3/smtp/email",
                headers={"api-key": "valid-key"},
                json_payload={"subject": "Test"},
                max_retries=2,
            )

            assert resp is not None
            assert resp.status_code == 200
            assert mock_post.call_count == 3
            # Exponential backoff sleep calls: 0.5s, then 1.0s
            assert mock_sleep.call_count == 2
            mock_sleep.assert_any_call(0.5)
            mock_sleep.assert_any_call(1.0)


# -----------------------------------------------------------------------------
# Test 7: Secrets and OTPs Never Appear in Logs
# -----------------------------------------------------------------------------
def test_secrets_and_otps_never_appear_in_logs():
    secret_code = "849201"
    secret_api_key = "xkeysib-super-secret-key-12345"

    log_stream = io.StringIO()
    handler = logging.StreamHandler(log_stream)
    logger = logging.getLogger("safebite.email")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)

    try:
        mock_provider = MockRecordingProvider()
        send_verification_email("rupal.test@gmail.com", code=secret_code, provider=mock_provider)

        log_output = log_stream.getvalue()

        # OTP code must NEVER be logged
        assert secret_code not in log_output, "Raw OTP code was leaked in logs!"
        # API key must NEVER be logged
        assert secret_api_key not in log_output, "API key was leaked in logs!"
        # HTML body must NEVER be logged
        assert "<html>" not in log_output.lower()
    finally:
        logger.removeHandler(handler)


# -----------------------------------------------------------------------------
# Test 8: Subscription Congratulations Template & Content
# -----------------------------------------------------------------------------
def test_subscription_congrats_email_templates_and_sender():
    mock_provider = MockRecordingProvider()
    ok, err = send_subscription_congrats_email(
        to_email="premium.user@example.com",
        username="Rupal Sharma",
        plan_name="SafeBite Premium Monthly",
        expiry_str="07 Jan 2027",
        provider=mock_provider,
    )
    assert ok is True
    assert err is None
    assert len(mock_provider.sent_messages) == 1
    msg = mock_provider.sent_messages[0]
    assert "Congratulations" in msg["subject"]
    assert "SafeBite Premium Monthly" in msg["text"]
    assert "07 Jan 2027" in msg["text"]
    assert "Rupal Sharma" in msg["html"]
    assert "onrender.com" not in msg["html"].lower()

    hi_html = get_subscription_congrats_email_html("रूपल", plan_name="SafeBite Premium Yearly", expiry_str="07 Dec 2027", language="hi")
    hi_text = get_subscription_congrats_email_text("रूपल", plan_name="SafeBite Premium Yearly", expiry_str="07 Dec 2027", language="hi")
    assert "बधाई हो" in hi_html
    assert "बधाई हो" in hi_text


# -----------------------------------------------------------------------------
# Test 9: Welcome Email Sent Only to New Users & Congrats Email on Subscription
# -----------------------------------------------------------------------------
def test_welcome_email_only_new_users_and_congrats_on_subscription(monkeypatch, tmp_path):
    monkeypatch.setenv("TESTING", "true")
    import uuid
    import main
    from fastapi.testclient import TestClient
    from models import User, Subscription, CouponRedemption
    from database import get_db

    db = next(get_db())
    client = TestClient(main.app)

    welcome_calls = []
    congrats_calls = []

    class ImmediateThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=True):
            self._target = target
            self._args = args
            self._kwargs = kwargs or {}

        def start(self):
            if self._target:
                self._target(*self._args, **self._kwargs)

    monkeypatch.setattr(main.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(
        main,
        "send_welcome_email",
        lambda to_email, username=None, **kw: welcome_calls.append((to_email, username)) or (True, None),
    )
    monkeypatch.setattr(
        main,
        "send_subscription_congrats_email",
        lambda to_email, username=None, plan_name="", expiry_str=None, **kw: congrats_calls.append((to_email, username, plan_name, expiry_str)) or (True, None),
    )

    unique_suffix = uuid.uuid4().hex[:8]
    new_email = f"newuser_{unique_suffix}@example.com"
    existing_email = f"existing_{unique_suffix}@example.com"
    existing_username = f"ExistingUser_{unique_suffix}"

    # Pre-create existing verified user
    existing_user = User(
        username=existing_username,
        email=existing_email,
        hashed_password="hashed_pw_dummy",
        role="user",
        is_verified=True,
        email_verified=True,
        welcome_email_sent=True,
    )
    db.insert(existing_user)

    try:
        # 1. Existing user logging in via Google -> NO welcome email
        res_existing_google = client.post(
            "/auth/google",
            json={"email": existing_email, "name": "Existing User", "id_token": f"mock-google-{unique_suffix}"},
        )
        assert res_existing_google.status_code == 200
        assert len(welcome_calls) == 0

        # 2. Existing user hitting /auth/send-welcome -> skipped, NO welcome email
        existing_token = main.create_access_token(existing_username, "user")
        res_resend = client.post(
            "/auth/send-welcome",
            headers={"Authorization": f"Bearer {existing_token}"},
            json={"email": existing_email, "username": existing_username},
        )
        assert res_resend.status_code == 200
        assert res_resend.json().get("status") == "skipped"
        assert len(welcome_calls) == 0

        # 3. Brand-new user via Google Sign-In -> gets welcome email ONCE
        res_new_google_1 = client.post(
            "/auth/google",
            json={"email": new_email, "name": "New Tester", "id_token": f"mock-google-new-{unique_suffix}"},
        )
        assert res_new_google_1.status_code == 200
        assert len(welcome_calls) == 1
        assert welcome_calls[0][0] == new_email

        # Repeat Google sign-in by that same user -> still only 1 welcome email total
        res_new_google_2 = client.post(
            "/auth/google",
            json={"email": new_email, "name": "New Tester", "id_token": f"mock-google-new-{unique_suffix}"},
        )
        assert res_new_google_2.status_code == 200
        assert len(welcome_calls) == 1

        # 4. Play Subscription purchase -> sends congratulation email ONCE for that token
        purchase_token = f"sub_tok_{unique_suffix}"
        res_sub1 = client.post(
            "/api/subscription/verify",
            headers={"Authorization": f"Bearer {existing_token}"},
            json={
                "purchase_token": purchase_token,
                "product_id": "safebite_premium_monthly",
                "package_name": "com.safebite.app",
                "order_id": f"GPA.TEST-{unique_suffix}",
            },
        )
        assert res_sub1.status_code == 200
        assert len(congrats_calls) == 1
        assert congrats_calls[0][0] == existing_email
        assert "Monthly" in congrats_calls[0][2]

        # App startup re-sync of same purchase_token -> NO duplicate congrats email
        res_sub2 = client.post(
            "/api/subscription/verify",
            headers={"Authorization": f"Bearer {existing_token}"},
            json={
                "purchase_token": purchase_token,
                "product_id": "safebite_premium_monthly",
                "package_name": "com.safebite.app",
                "order_id": f"GPA.TEST-{unique_suffix}",
            },
        )
        assert res_sub2.status_code == 200
        assert len(congrats_calls) == 1

        # 5. Coupon redemption -> also sends congratulation email
        coupon_token = res_new_google_1.json()["token"]
        res_coupon = client.post(
            "/api/coupons/redeem",
            headers={"Authorization": f"Bearer {coupon_token}"},
            json={"code": "NEMI100"},
        )
        assert res_coupon.status_code == 200
        assert len(congrats_calls) == 2
        assert congrats_calls[1][0] == new_email
        assert "NEMI100" in congrats_calls[1][2]
    finally:
        u1 = db.find_one(User, {"email": existing_email})
        if u1:
            db.delete_many(Subscription, {"user_id": u1.id})
            db.delete(u1)
        u2 = db.find_one(User, {"email": new_email})
        if u2:
            db.delete_many(Subscription, {"user_id": u2.id})
            db.delete_many(CouponRedemption, {"user_id": u2.id})
            db.delete(u2)
