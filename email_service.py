"""SafeBite Transactional Email Service.

Switches outbound email from personal Gmail / SMTP to standard HTTPS transactional
email APIs (Brevo and Resend) using the custom domain safebita.me.

Zero hardcoded credentials. All configuration loaded from environment variables.
"""

from abc import ABC, abstractmethod
from email.utils import parseaddr
import datetime
import logging
import os
import re
import secrets
import time
from typing import Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("safebite.email")

# ---------------------------------------------------------------------------
# Configuration & Constants (Loaded from Environment Variables)
# ---------------------------------------------------------------------------
EMAIL_PROVIDER_NAME = os.getenv("EMAIL_PROVIDER", "brevo").strip().lower()
EMAIL_API_KEY = os.getenv("EMAIL_API_KEY", "").strip()
EMAIL_FROM = os.getenv("EMAIL_FROM", "SafeBite <noreply@safebita.me>").strip()
EMAIL_REPLY_TO = os.getenv("EMAIL_REPLY_TO", "support@safebita.me").strip()
APP_URL = os.getenv("APP_URL", "https://safebita.me").strip().rstrip("/")
EMAIL_DAILY_CAP = int(os.getenv("EMAIL_DAILY_CAP", "250"))
EMAIL_ENABLED = os.getenv("EMAIL_ENABLED", "true").strip().lower() in ("true", "1", "yes")

VERIFICATION_CODE_EXPIRE_MINUTES = int(os.getenv("VERIFICATION_CODE_EXPIRE_MINUTES", "10"))
VERIFICATION_RESEND_COOLDOWN_SECONDS = int(os.getenv("VERIFICATION_RESEND_COOLDOWN_SECONDS", "60"))

# Generic user-facing error message (never expose provider error details)
GENERIC_SEND_ERROR = "We couldn't send the email. Please try again in a few minutes."


# ---------------------------------------------------------------------------
# Utility Functions
# ---------------------------------------------------------------------------
def mask_email(email: str) -> str:
    """Mask email for privacy in logs (e.g. j***e@safebita.me)."""
    if not email or "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


def normalize_email(email: str) -> str:
    """Normalize and lowercase email address."""
    return (email or "").strip().lower()


def is_valid_email_format(email: str) -> bool:
    """Validate RFC 5322 compliant email address pattern."""
    if not email or len(email) > 254:
        return False
    clean = normalize_email(email)
    pattern = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
    return bool(re.match(pattern, clean))


def clean_display_name(raw_name: Optional[str]) -> Optional[str]:
    """Extract real user display name.

    Returns None for missing or auto-generated usernames like 'Nemi34913'.
    """
    if not raw_name:
        return None
    name = raw_name.strip()
    if not name or len(name) < 2:
        return None
    lower = name.lower()
    # Reject generic defaults
    if lower in ("user", "demo_user", "guest", "guest_user", "admin", "friend", "healthexplorer", "health explorer"):
        return None
    # Reject auto-generated alphanumeric pattern e.g. 'Nemi34913', 'user8472', 'User123'
    if re.search(r"^[a-zA-Z]+[0-9]{3,}$", name):
        return None
    # Reject high digit density (e.g. UUID, timestamp appended names)
    digit_count = sum(c.isdigit() for c in name)
    if digit_count >= 3 and (digit_count / len(name)) > 0.3:
        return None
    return name


# ---------------------------------------------------------------------------
# Rate Limiting & Daily Cap Protection
# ---------------------------------------------------------------------------
class EmailRateLimiter:
    """In-memory rate limiter for OTP dispatches per email address, per IP, and global daily cap."""

    def __init__(self, daily_cap: int = EMAIL_DAILY_CAP):
        self.daily_cap = daily_cap
        self._address_history: Dict[str, List[float]] = {}
        self._ip_history: Dict[str, List[float]] = {}
        self._daily_count = 0
        self._daily_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

    def _cleanup(self, history: Dict[str, List[float]], key: str, window_seconds: float, now: float) -> List[float]:
        timestamps = history.get(key, [])
        valid = [t for t in timestamps if now - t < window_seconds]
        if valid:
            history[key] = valid
        else:
            history.pop(key, None)
        return valid

    def check_and_record(self, email: str, ip: Optional[str] = None) -> Tuple[bool, Optional[str]]:
        now = time.time()
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

        # 1. Reset daily count on new UTC day
        if today != self._daily_date:
            self._daily_date = today
            self._daily_count = 0

        # 2. Check Global Daily Cap
        if self._daily_count >= self.daily_cap:
            logger.warning(
                "Global email daily cap (%d) hit for date %s. Suppressing email to %s",
                self.daily_cap,
                self._daily_date,
                mask_email(email),
            )
            return False, GENERIC_SEND_ERROR

        # 3. Rate limit per email address: 3 per hour (3600 seconds)
        addr_key = normalize_email(email)
        recent_addr = self._cleanup(self._address_history, addr_key, 3600.0, now)
        if len(recent_addr) >= 3:
            logger.warning("OTP email rate limit exceeded for address: %s (limit 3/hr)", mask_email(addr_key))
            return False, GENERIC_SEND_ERROR

        # 4. Rate limit per IP address: 10 per hour (3600 seconds)
        if ip:
            clean_ip = ip.strip()
            recent_ip = self._cleanup(self._ip_history, clean_ip, 3600.0, now)
            if len(recent_ip) >= 10:
                logger.warning("OTP email rate limit exceeded for IP: %s (limit 10/hr)", clean_ip)
                return False, GENERIC_SEND_ERROR

        # Record dispatch
        self._address_history.setdefault(addr_key, []).append(now)
        if ip:
            self._ip_history.setdefault(ip.strip(), []).append(now)
        self._daily_count += 1
        return True, None

    def reset_for_tests(self):
        """Helper for unit tests."""
        self._address_history.clear()
        self._ip_history.clear()
        self._daily_count = 0
        self._daily_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


email_rate_limiter = EmailRateLimiter()


# ---------------------------------------------------------------------------
# Email Provider Interface & HTTPS Implementations
# ---------------------------------------------------------------------------
class EmailProvider(ABC):
    """Abstract transactional email provider."""

    @abstractmethod
    def send(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        plain_text: str,
        from_header: str = EMAIL_FROM,
        reply_to: str = EMAIL_REPLY_TO,
    ) -> Tuple[bool, Optional[str]]:
        """Send email via provider HTTPS API.

        Returns (success: bool, provider_message_id: Optional[str]).
        """
        pass


def _http_post_with_retry(
    url: str,
    headers: dict,
    json_payload: dict,
    timeout: float = 10.0,
    max_retries: int = 2,
) -> Optional[requests.Response]:
    """Execute HTTPS POST with exponential backoff on 5xx and timeouts.

    Never retries 4xx client errors. Timeout fixed at 10.0 seconds per call.
    """
    attempt = 0
    while attempt <= max_retries:
        try:
            resp = requests.post(url, headers=headers, json=json_payload, timeout=timeout)
            # Never retry 4xx errors
            if 400 <= resp.status_code < 500:
                logger.warning("Email provider returned client error status %d. Not retrying.", resp.status_code)
                return resp
            # Return immediately on success
            if resp.status_code in (200, 201, 202):
                return resp
            # 5xx error: eligible for retry
            logger.warning("Email provider returned status %d on attempt %d.", resp.status_code, attempt + 1)
        except (requests.Timeout, requests.ConnectionError) as req_err:
            logger.warning("Email provider connection issue on attempt %d: %s", attempt + 1, type(req_err).__name__)
        except Exception as ex:
            logger.warning("Unexpected error during email dispatch on attempt %d: %s", attempt + 1, type(ex).__name__)

        attempt += 1
        if attempt <= max_retries:
            backoff_seconds = 0.5 * (2 ** (attempt - 1))
            time.sleep(backoff_seconds)

    return None


class BrevoEmailProvider(EmailProvider):
    """Brevo (formerly Sendinblue) transactional email provider over HTTPS API."""

    def __init__(self, api_key: str = EMAIL_API_KEY):
        self.api_key = api_key
        self.endpoint = "https://api.brevo.com/v3/smtp/email"

    def send(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        plain_text: str,
        from_header: str = EMAIL_FROM,
        reply_to: str = EMAIL_REPLY_TO,
    ) -> Tuple[bool, Optional[str]]:
        sender_name, sender_email = parseaddr(from_header)
        sender_name = sender_name or "SafeBite"
        sender_email = sender_email or "noreply@safebita.me"

        headers = {
            "accept": "application/json",
            "api-key": self.api_key,
            "content-type": "application/json",
        }
        payload = {
            "sender": {"name": sender_name, "email": sender_email},
            "to": [{"email": to_email}],
            "replyTo": {"name": "SafeBite Support", "email": reply_to},
            "subject": subject,
            "htmlContent": html_content,
            "textContent": plain_text,
        }

        resp = _http_post_with_retry(self.endpoint, headers=headers, json_payload=payload)
        if resp is not None and resp.status_code in (200, 201, 202):
            try:
                data = resp.json()
                msg_id = str(data.get("messageId", "brevo-ok"))
            except Exception:
                msg_id = "brevo-ok"
            logger.info("Delivery status: SUCCESS | Provider: Brevo | Message ID: %s", msg_id)
            return True, msg_id

        status_code = resp.status_code if resp is not None else 0
        logger.warning("Delivery status: FAILED | Provider: Brevo | HTTP Status: %d", status_code)
        return False, None


class ResendEmailProvider(EmailProvider):
    """Resend transactional email provider over HTTPS API."""

    def __init__(self, api_key: str = EMAIL_API_KEY):
        self.api_key = api_key
        self.endpoint = "https://api.resend.com/emails"

    def send(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        plain_text: str,
        from_header: str = EMAIL_FROM,
        reply_to: str = EMAIL_REPLY_TO,
    ) -> Tuple[bool, Optional[str]]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "from": from_header,
            "to": [to_email],
            "reply_to": reply_to,
            "subject": subject,
            "html": html_content,
            "text": plain_text,
        }

        resp = _http_post_with_retry(self.endpoint, headers=headers, json_payload=payload)
        if resp is not None and resp.status_code in (200, 201, 202):
            try:
                data = resp.json()
                msg_id = str(data.get("id", "resend-ok"))
            except Exception:
                msg_id = "resend-ok"
            logger.info("Delivery status: SUCCESS | Provider: Resend | Message ID: %s", msg_id)
            return True, msg_id

        status_code = resp.status_code if resp is not None else 0
        logger.warning("Delivery status: FAILED | Provider: Resend | HTTP Status: %d", status_code)
        return False, None


class ConsoleEmailProvider(EmailProvider):
    """Console email provider for local development and testing.

    Never logs raw OTP in production mode.
    """

    def send(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        plain_text: str,
        from_header: str = EMAIL_FROM,
        reply_to: str = EMAIL_REPLY_TO,
    ) -> Tuple[bool, Optional[str]]:
        is_prod = os.getenv("ENVIRONMENT", "").lower() in ("prod", "production") or os.getenv("PRODUCTION", "").lower() in ("1", "true")
        clean_target = mask_email(to_email)
        msg_id = f"console-{secrets.token_hex(6)}"

        if is_prod:
            logger.info("Delivery status: SUCCESS | Provider: Console (prod simulation) | To: %s | Subject: %s | Message ID: %s", clean_target, subject, msg_id)
        else:
            logger.info("Delivery status: SUCCESS | Provider: Console (dev) | To: %s | Subject: %s | Message ID: %s", clean_target, subject, msg_id)

        return True, msg_id


def get_email_provider() -> EmailProvider:
    """Factory to retrieve configured email provider instance."""
    provider_name = os.getenv("EMAIL_PROVIDER", EMAIL_PROVIDER_NAME).strip().lower()
    api_key = os.getenv("EMAIL_API_KEY", "").strip()

    if provider_name == "console" or not api_key:
        return ConsoleEmailProvider()
    elif provider_name == "resend":
        return ResendEmailProvider(api_key=api_key)
    else:
        # Default to Brevo
        return BrevoEmailProvider(api_key=api_key)


def is_email_configured() -> bool:
    """Returns True if transactional email is configured and enabled."""
    enabled = os.getenv("EMAIL_ENABLED", "true" if EMAIL_ENABLED else "false").strip().lower() in ("true", "1", "yes")
    if not enabled:
        return False
    provider = os.getenv("EMAIL_PROVIDER", EMAIL_PROVIDER_NAME).strip().lower()
    if provider == "console":
        return True
    return bool(os.getenv("EMAIL_API_KEY", "").strip())


# Backward compatibility alias
def is_smtp_configured() -> bool:
    return is_email_configured()


# ---------------------------------------------------------------------------
# Templates: Verification (OTP) & Welcome Emails
# ---------------------------------------------------------------------------
def get_verification_email_text(code: str) -> str:
    """Short, focused plain-text body for OTP verification."""
    return f"""Your SafeBite verification code is:

{code}

This code expires in 10 minutes.

If you didn't ask for this, you can ignore this email.

Need help? Contact support@safebita.me
"""


def get_verification_email_html(code: str) -> str:
    """Clean, minimalist 600px HTML verification email.

    No marketing, no buttons, no tracking pixels, dark-mode readable.
    """
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Your SafeBite Code</title>
</head>
<body style="margin:0;padding:24px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;background-color:#0F172A;color:#F8FAFC;">
  <div style="max-width:600px;margin:0 auto;background:#1E293B;border-radius:14px;border:1px solid #334155;padding:32px;box-sizing:border-box;">
    <div style="font-size:22px;font-weight:800;color:#10B981;margin-bottom:16px;">
      SafeBite
    </div>
    <div style="font-size:16px;color:#CBD5E1;line-height:1.5;margin-bottom:20px;">
      Use the following verification code to access your account:
    </div>
    <div style="background:#0F172A;border:2px dashed #10B981;border-radius:10px;padding:20px;text-align:center;margin:24px 0;">
      <div style="font-size:36px;font-weight:800;letter-spacing:8px;color:#10B981;font-family:monospace;">
        {code}
      </div>
    </div>
    <div style="font-size:14px;color:#94A3B8;line-height:1.6;margin-bottom:24px;">
      This code expires in 10 minutes.<br>
      If you didn't ask for this, you can ignore this email.
    </div>
    <div style="border-top:1px solid #334155;padding-top:16px;font-size:12px;color:#64748B;">
      Need help? Contact <a href="mailto:support@safebita.me" style="color:#10B981;text-decoration:none;">support@safebita.me</a>
    </div>
  </div>
</body>
</html>
"""


def get_welcome_email_text(display_name: Optional[str] = None, language: str = "en") -> str:
    """Plain-text welcome email with 3 short start lines, APP_URL button link, and disclaimer."""
    is_hindi = (language or "").strip().lower() == "hi"

    if is_hindi:
        greeting = f"नमस्ते {display_name}," if display_name else "नमस्ते,"
        return f"""{greeting}

SafeBite में आपका स्वागत है!

शुरू करने के लिए 3 आसान कदम:
1. किसी भी पैकेज्ड फ़ूड के लेबल को फ़ोन कैमरे से स्कैन करें।
2. स्पष्ट स्वास्थ्य निर्णय (Health Verdict) और पोषण विवरण पढ़ें।
3. अपने प्रोफ़ाइल में एलर्जी चेतावनियाँ और खान-पान प्राथमिकताएं सेट करें।

वेबसाइट पर जाएं: {APP_URL}

SafeBite केवल सामान्य पोषण जानकारी के लिए है और यह चिकित्सीय सलाह नहीं है।
गोपनीयता नीति: {APP_URL}/privacy.html
नियम और शर्तें: {APP_URL}/terms.html
सहायता: support@safebita.me
"""
    else:
        greeting = f"Hello {display_name}," if display_name else "Hi there,"
        return f"""{greeting}

Welcome to SafeBite!

Three quick ways to get started:
1. Scan any packaged food label with your phone camera.
2. Read the clear health verdict and nutritional breakdown.
3. Set your allergen alerts and dietary preferences in your profile.

Visit website: {APP_URL}

SafeBite is for general nutrition information and is not medical advice.
Privacy Policy: {APP_URL}/privacy.html
Terms of Use: {APP_URL}/terms.html
Support: support@safebita.me
"""


def get_welcome_email_html(display_name: Optional[str] = None, language: str = "en") -> str:
    """HTML welcome email: max 600px width, dark-mode readable, no remote images."""
    is_hindi = (language or "").strip().lower() == "hi"

    if is_hindi:
        greeting = f"नमस्ते <strong>{display_name}</strong>," if display_name else "नमस्ते,"
        welcome_sub = "स्वस्थ और सुरक्षित खान-पान के लिए आपका AI साथी।"
        step1 = "<strong>फ़ूड लेबल स्कैन करें:</strong> किसी भी पैकेज्ड खाने का लेबल फ़ोन कैमरे से स्कैन करें।"
        step2 = "<strong>निर्णय पढ़ें:</strong> तुरंत स्पष्ट हेल्थ स्कोर और पोषण विवरण देखें।"
        step3 = "<strong>प्राथमिकताएं सेट करें:</strong> अपनी एलर्जी चेतावनियाँ और डाइट प्रोफाइल कस्टमाइज़ करें।"
        cta_text = "SafeBite खोलें"
        disclaimer = "SafeBite केवल सामान्य पोषण जानकारी के लिए है और यह चिकित्सीय सलाह नहीं है।"
        privacy_text = "गोपनीयता नीति"
        terms_text = "नियम एवं शर्तें"
    else:
        greeting = f"Hello <strong>{display_name}</strong>," if display_name else "Hi there,"
        welcome_sub = "Your personal AI food safety and nutrition guide."
        step1 = "<strong>Scan a label:</strong> Point your camera at any packaged food nutrition label."
        step2 = "<strong>Read the verdict:</strong> View clear health scores and nutrient breakdowns instantly."
        step3 = "<strong>Set your profile:</strong> Personalize your allergen alerts and dietary preferences."
        cta_text = "Explore SafeBite"
        disclaimer = "SafeBite is for general nutrition information and is not medical advice."
        privacy_text = "Privacy Policy"
        terms_text = "Terms of Use"

    return f"""<!DOCTYPE html>
<html lang="{ 'hi' if is_hindi else 'en' }">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Welcome to SafeBite</title>
</head>
<body style="margin:0;padding:24px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;background-color:#0F172A;color:#F8FAFC;">
  <div style="max-width:600px;margin:0 auto;background:#1E293B;border-radius:14px;border:1px solid #334155;padding:32px;box-sizing:border-box;">
    <div style="font-size:24px;font-weight:800;color:#10B981;margin-bottom:8px;">
      SafeBite
    </div>
    <div style="font-size:14px;color:#94A3B8;margin-bottom:24px;">
      {welcome_sub}
    </div>

    <div style="font-size:16px;color:#F8FAFC;line-height:1.6;margin-bottom:20px;">
      {greeting}
    </div>

    <div style="background:#0F172A;border:1px solid #334155;border-radius:10px;padding:20px;margin:20px 0;">
      <div style="font-size:14px;color:#CBD5E1;line-height:1.7;">
        1. {step1}<br>
        2. {step2}<br>
        3. {step3}
      </div>
    </div>

    <div style="text-align:center;margin:28px 0;">
      <a href="{APP_URL}" style="display:inline-block;background:#10B981;color:#FFFFFF;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:14px;" target="_blank">
        {cta_text} &rarr;
      </a>
    </div>

    <div style="border-top:1px solid #334155;padding-top:20px;font-size:12px;color:#64748B;line-height:1.6;">
      {disclaimer}<br><br>
      <a href="{APP_URL}/privacy.html" style="color:#10B981;text-decoration:none;">{privacy_text}</a> &bull;
      <a href="{APP_URL}/terms.html" style="color:#10B981;text-decoration:none;">{terms_text}</a> &bull;
      <a href="mailto:support@safebita.me" style="color:#10B981;text-decoration:none;">support@safebita.me</a>
    </div>
  </div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# High-Level Email Dispatch Functions
# ---------------------------------------------------------------------------
def send_verification_email(
    to_email: str,
    code: Optional[str] = None,
    verification_code: Optional[str] = None,
    username: Optional[str] = None,
    client_ip: Optional[str] = None,
    provider: Optional[EmailProvider] = None,
) -> Tuple[bool, Optional[str]]:
    """Send verification OTP email to user.

    Subject: 'Your SafeBite code: 123456'.
    Returns (success: bool, error_message: Optional[str]).
    Never exposes provider error strings to caller.
    """
    clean_target = normalize_email(to_email)
    if not is_valid_email_format(clean_target):
        return False, "Invalid email address format."

    final_code = (code or verification_code or "").strip()
    if not final_code:
        return False, "Verification code is missing."

    # Rate limiting & daily cap check
    allowed, rate_err = email_rate_limiter.check_and_record(clean_target, ip=client_ip)
    if not allowed:
        return False, rate_err or GENERIC_SEND_ERROR

    subject = f"Your SafeBite code: {final_code}"
    plain_text = get_verification_email_text(final_code)
    html_content = get_verification_email_html(final_code)

    active_provider = provider or get_email_provider()
    try:
        ok, msg_id = active_provider.send(
            to_email=clean_target,
            subject=subject,
            html_content=html_content,
            plain_text=plain_text,
            from_header=EMAIL_FROM,
            reply_to=EMAIL_REPLY_TO,
        )
        if ok:
            return True, None
        return False, GENERIC_SEND_ERROR
    except Exception as ex:
        logger.error("Exception during verification email dispatch to %s: %s", mask_email(clean_target), type(ex).__name__)
        return False, GENERIC_SEND_ERROR


def send_welcome_email(
    to_email: str,
    username: Optional[str] = None,
    language: str = "en",
    provider: Optional[EmailProvider] = None,
) -> Tuple[bool, Optional[str]]:
    """Send Welcome email once after successful verification.

    Subject: 'Welcome to SafeBite'.
    Greeting uses clean real display name; otherwise 'Hi there'.
    """
    clean_target = normalize_email(to_email)
    if not is_valid_email_format(clean_target):
        return False, "Invalid email address format."

    real_display_name = clean_display_name(username)

    subject = "Welcome to SafeBite"
    plain_text = get_welcome_email_text(real_display_name, language=language)
    html_content = get_welcome_email_html(real_display_name, language=language)

    active_provider = provider or get_email_provider()
    try:
        ok, msg_id = active_provider.send(
            to_email=clean_target,
            subject=subject,
            html_content=html_content,
            plain_text=plain_text,
            from_header=EMAIL_FROM,
            reply_to=EMAIL_REPLY_TO,
        )
        if ok:
            return True, None
        return False, GENERIC_SEND_ERROR
    except Exception as ex:
        logger.error("Exception during welcome email dispatch to %s: %s", mask_email(clean_target), type(ex).__name__)
        return False, GENERIC_SEND_ERROR


def get_subscription_congrats_email_text(
    display_name: Optional[str] = None,
    plan_name: str = "SafeBite Premium",
    expiry_str: Optional[str] = None,
    language: str = "en",
) -> str:
    """Plain-text congratulation email sent when a user activates SafeBite Premium."""
    is_hindi = (language or "").strip().lower() == "hi"
    plan_line = f"{plan_name}" + (f" (Active until {expiry_str})" if expiry_str else "")

    if is_hindi:
        greeting = f"नमस्ते {display_name}," if display_name else "नमस्ते,"
        return f"""{greeting}

बधाई हो! आपका {plan_line} अब सक्रिय है।

अब आपको मिलते हैं सभी प्रीमियम लाभ:
1. 100% विज्ञापन-मुक्त (Ad-Free) अनुभव।
2. अनलिमिटेड NutriCoach AI चैट और पर्सनल डाइट सलाह।
3. साप्ताहिक हेल्थ रिपोर्ट्स और PDF एक्सपोर्ट।
4. प्राथमिकता वाले स्मार्ट फ़ूड और एलर्जी अलर्ट।

SafeBite खोलें: {APP_URL}

SafeBite का उपयोग करने के लिए धन्यवाद!

---
SafeBite केवल सामान्य पोषण जानकारी के लिए है और यह चिकित्सीय सलाह नहीं है।
गोपनीयता नीति: {APP_URL}/privacy.html
नियम एवं शर्तें: {APP_URL}/terms.html
सहायता: support@safebita.me
"""

    greeting = f"Congratulations, {display_name}!" if display_name else "Congratulations!"
    return f"""{greeting}

Your {plan_line} subscription is now active!

What's unlocked for you:
1. 100% Ad-Free scanning and browsing experience.
2. Unlimited NutriCoach AI chat and personalized nutrition guidance.
3. Weekly nutrition & health reports with PDF export.
4. Priority smart ingredient, sugar, and allergen alerts.

Open SafeBite: {APP_URL}

Thank you for upgrading to SafeBite Premium!

---
SafeBite is for general nutrition information and is not medical advice.
Privacy Policy: {APP_URL}/privacy.html
Terms of Use: {APP_URL}/terms.html
Support: support@safebita.me
"""


def get_subscription_congrats_email_html(
    display_name: Optional[str] = None,
    plan_name: str = "SafeBite Premium",
    expiry_str: Optional[str] = None,
    language: str = "en",
) -> str:
    """HTML congratulation email sent after taking a SafeBite Premium subscription."""
    is_hindi = (language or "").strip().lower() == "hi"
    safe_plan = plan_name or "SafeBite Premium"

    if is_hindi:
        badge_text = "प्रीमियम सक्रिय"
        headline = f"बधाई हो{f', {display_name}' if display_name else ''}!"
        sub = f"आपका <strong>{safe_plan}</strong> सब्सक्रिप्शन अब सक्रिय है।"
        expiry_label = f"वैधता: <strong>{expiry_str}</strong>" if expiry_str else "सभी प्रीमियम सुविधाएँ अनलॉक हो गई हैं।"
        perk1 = "<strong>100% Ad-Free अनुभव:</strong> बिना किसी विज्ञापन के फ़ूड स्कैन करें।"
        perk2 = "<strong>अनलिमिटेड NutriCoach AI:</strong> 24/7 पर्सनल डाइट और एलर्जी सलाह।"
        perk3 = "<strong>साप्ताहिक हेल्थ रिपोर्ट:</strong> डिटेल न्यूट्रिशन चार्ट और PDF एक्सपोर्ट।"
        cta_text = "SafeBite Premium शुरू करें"
        disclaimer = "SafeBite केवल सामान्य पोषण जानकारी के लिए है और यह चिकित्सीय सलाह नहीं है।"
        privacy_text = "गोपनीयता नीति"
        terms_text = "नियम एवं शर्तें"
    else:
        badge_text = "PREMIUM ACTIVE"
        headline = f"Congratulations{f', {display_name}' if display_name else ''}!"
        sub = f"Your <strong>{safe_plan}</strong> subscription is now active."
        expiry_label = f"Valid until: <strong>{expiry_str}</strong>" if expiry_str else "All SafeBite Premium benefits are now unlocked."
        perk1 = "<strong>100% Ad-Free Experience:</strong> Scan labels, barcodes, and dishes with zero interruptions."
        perk2 = "<strong>Unlimited NutriCoach AI:</strong> Get personalized diabetes, allergy, and nutrition guidance 24/7."
        perk3 = "<strong>Weekly Health Reports:</strong> Detailed macro insights and PDF exports whenever you need them."
        cta_text = "Enjoy SafeBite Premium"
        disclaimer = "SafeBite is for general nutrition information and is not medical advice."
        privacy_text = "Privacy Policy"
        terms_text = "Terms of Use"

    return f"""<!DOCTYPE html>
<html lang="{ 'hi' if is_hindi else 'en' }">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Congratulations - SafeBite Premium</title>
</head>
<body style="margin:0;padding:24px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;background-color:#0F172A;color:#F8FAFC;">
  <div style="max-width:600px;margin:0 auto;background:#1E293B;border-radius:14px;border:1px solid #334155;padding:32px;box-sizing:border-box;">
    <div style="display:inline-block;background:#064E3B;color:#34D399;border:1px solid #10B981;border-radius:999px;padding:4px 12px;font-size:11px;font-weight:800;letter-spacing:0.6px;margin-bottom:14px;">
      {badge_text}
    </div>
    <div style="font-size:24px;font-weight:800;color:#F8FAFC;margin-bottom:8px;">
      {headline}
    </div>
    <div style="font-size:15px;color:#CBD5E1;line-height:1.6;margin-bottom:12px;">
      {sub}
    </div>
    <div style="font-size:13px;color:#34D399;margin-bottom:20px;">
      {expiry_label}
    </div>

    <div style="background:#0F172A;border:1px solid #334155;border-radius:10px;padding:20px;margin:20px 0;">
      <div style="font-size:14px;color:#CBD5E1;line-height:1.8;">
        1. {perk1}<br>
        2. {perk2}<br>
        3. {perk3}
      </div>
    </div>

    <div style="text-align:center;margin:28px 0;">
      <a href="{APP_URL}" style="display:inline-block;background:#10B981;color:#FFFFFF;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:14px;" target="_blank">
        {cta_text} &rarr;
      </a>
    </div>

    <div style="border-top:1px solid #334155;padding-top:20px;font-size:12px;color:#64748B;line-height:1.6;">
      {disclaimer}<br><br>
      <a href="{APP_URL}/privacy.html" style="color:#10B981;text-decoration:none;">{privacy_text}</a> &bull;
      <a href="{APP_URL}/terms.html" style="color:#10B981;text-decoration:none;">{terms_text}</a> &bull;
      <a href="mailto:support@safebita.me" style="color:#10B981;text-decoration:none;">support@safebita.me</a>
    </div>
  </div>
</body>
</html>
"""


def send_subscription_congrats_email(
    to_email: str,
    username: Optional[str] = None,
    plan_name: str = "SafeBite Premium",
    expiry_str: Optional[str] = None,
    language: str = "en",
    provider: Optional[EmailProvider] = None,
) -> Tuple[bool, Optional[str]]:
    """Send congratulation email after a user activates SafeBite Premium."""
    clean_target = normalize_email(to_email)
    if not is_valid_email_format(clean_target):
        return False, "Invalid email address format."

    real_display_name = clean_display_name(username)
    subject = "Congratulations! Your SafeBite Premium is Active"
    plain_text = get_subscription_congrats_email_text(
        real_display_name, plan_name=plan_name, expiry_str=expiry_str, language=language
    )
    html_content = get_subscription_congrats_email_html(
        real_display_name, plan_name=plan_name, expiry_str=expiry_str, language=language
    )

    active_provider = provider or get_email_provider()
    try:
        ok, _ = active_provider.send(
            to_email=clean_target,
            subject=subject,
            html_content=html_content,
            plain_text=plain_text,
            from_header=EMAIL_FROM,
            reply_to=EMAIL_REPLY_TO,
        )
        if ok:
            return True, None
        return False, GENERIC_SEND_ERROR
    except Exception as ex:
        logger.error(
            "Exception during subscription congrats email dispatch to %s: %s",
            mask_email(clean_target),
            type(ex).__name__,
        )
        return False, GENERIC_SEND_ERROR
