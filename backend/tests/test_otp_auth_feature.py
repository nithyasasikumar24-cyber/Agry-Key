"""Unit and integration tests for the mobile-number OTP authentication feature."""

from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
import pytest

from app.main import app
from app.core.config import settings
from app.core.database import SessionLocal
from app.models.user import User, FarmerProfile, OTPRecord, UserRole
from app.routers.auth import reset_otp_rate_limiters
from app.utils.phone import normalize_indian_phone

client = TestClient(app)


def _clear_http_rate_limiter() -> None:
    """Clear in-memory RateLimitMiddleware buckets so auth tests don't exhaust shared TestClient IP quota."""
    layer = getattr(app, "middleware_stack", None)
    while layer is not None:
        if hasattr(layer, "requests") and hasattr(layer, "max_requests"):
            layer.requests.clear()
        layer = getattr(layer, "app", None)


@pytest.fixture(autouse=True)
def reset_rate_limits():
    """Resets rate limiting queue between test runs."""
    reset_otp_rate_limiters()
    _clear_http_rate_limiter()
    yield
    reset_otp_rate_limiters()
    _clear_http_rate_limiter()



def test_phone_normalization():
    """Validates that various common Indian phone formats normalize to +91XXXXXXXXXX."""
    assert normalize_indian_phone("9876543210") == "+919876543210"
    assert normalize_indian_phone("+91 98765 43210") == "+919876543210"
    assert normalize_indian_phone("09876543210") == "+919876543210"
    assert normalize_indian_phone("919876543210") == "+919876543210"
    assert normalize_indian_phone("+919876543210") == "+919876543210"
    assert normalize_indian_phone(" +91-98765-43210 ") == "+919876543210"

    # Invalid formats
    with pytest.raises(ValueError):
        normalize_indian_phone("12345")
    with pytest.raises(ValueError):
        normalize_indian_phone("1876543210")  # Does not start with 6-9
    with pytest.raises(ValueError):
        normalize_indian_phone("")


def test_otp_flow_new_farmer(monkeypatch):
    """
    Validates end-to-end OTP flow for a new farmer:
    Request OTP -> Development banner printed -> Store SHA-256 hash -> Verify -> Auto-create account + tokens.
    """
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "555123")
    test_phone = "9811122233"
    expected_norm_phone = "+919811122233"

    # Clean up test user if previously existed
    db = SessionLocal()
    existing = db.query(User).filter_by(phone_number=expected_norm_phone).first()
    if existing:
        if existing.profile:
            db.delete(existing.profile)
            db.commit()
        db.delete(existing)
        db.commit()
    db.close()

    # 1. Request OTP via /api/auth/request-otp
    resp = client.post("/api/auth/request-otp", json={"phone_number": test_phone})
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["expires_in_seconds"] == 300
    # Crucial security assertion: OTP code must NOT be returned in API response
    assert "otp" not in data or data.get("otp") is None

    # 2. Verify OTPRecord stores SHA-256 hash (64 hex characters)
    db = SessionLocal()
    record = (
        db.query(OTPRecord)
        .filter_by(phone_number=expected_norm_phone)
        .order_by(OTPRecord.created_at.desc())
        .first()
    )
    assert record is not None
    assert len(record.otp_code) == 64
    assert record.is_verified is False
    assert record.attempts == 0
    db.close()

    # 3. Wrong OTP returns error and increments attempt counter
    wrong_resp = client.post(
        "/api/auth/verify-otp",
        json={"phone_number": test_phone, "otp": "999999"},
    )
    assert wrong_resp.status_code == 400
    assert "Invalid OTP" in wrong_resp.json()["detail"]

    # 4. Correct OTP succeeds and auto-creates farmer account
    verify_resp = client.post(
        "/api/auth/verify-otp",
        json={"phone_number": test_phone, "otp": "555123"},
    )
    assert verify_resp.status_code == 200
    auth_data = verify_resp.json()
    assert auth_data["token_type"] == "bearer"
    assert auth_data["is_new_user"] is True
    assert auth_data["access_token"] != ""
    assert auth_data["refresh_token"] != ""
    assert auth_data["user"]["phone_number"] == expected_norm_phone
    assert auth_data["user"]["role"] == "FARMER"


def test_otp_flow_existing_farmer(monkeypatch):
    """
    Validates that an existing farmer is logged into their existing account without creating duplicate accounts.
    """
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "777888")
    test_phone = "+91 98111 22233"  # Same farmer as above
    expected_norm_phone = "+919811122233"

    # Request OTP
    resp = client.post("/api/v1/auth/request-otp", json={"phone_number": test_phone})
    assert resp.status_code == 200

    # Verify OTP
    verify_resp = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": test_phone, "otp": "777888"},
    )
    assert verify_resp.status_code == 200
    auth_data = verify_resp.json()
    assert auth_data["is_new_user"] is False  # Existing farmer!
    assert auth_data["user"]["phone_number"] == expected_norm_phone

    # Verify no duplicate user was created
    db = SessionLocal()
    users = db.query(User).filter_by(phone_number=expected_norm_phone).all()
    assert len(users) == 1
    db.close()


def test_otp_expiry(monkeypatch):
    """Validates that expired OTP records are rejected."""
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "111222")
    test_phone = "9700011122"
    expected_norm_phone = "+919700011122"

    client.post("/api/auth/request-otp", json={"phone_number": test_phone})

    # Artificially expire the record in DB
    db = SessionLocal()
    record = (
        db.query(OTPRecord)
        .filter_by(phone_number=expected_norm_phone)
        .order_by(OTPRecord.created_at.desc())
        .first()
    )
    record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    db.close()

    # Attempt to verify expired OTP
    verify_resp = client.post(
        "/api/auth/verify-otp",
        json={"phone_number": test_phone, "otp": "111222"},
    )
    assert verify_resp.status_code == 400
    assert "expired" in verify_resp.json()["detail"].lower()


def test_otp_attempt_limits(monkeypatch):
    """Validates that after 5 failed attempts, the OTP is locked."""
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "333444")
    test_phone = "9800099900"

    client.post("/api/auth/request-otp", json={"phone_number": test_phone})

    # Fail 5 times
    for _ in range(5):
        resp = client.post("/api/auth/verify-otp", json={"phone_number": test_phone, "otp": "000000"})
        assert resp.status_code == 400

    # 6th attempt (even with correct code) should be rejected due to attempt limit
    locked_resp = client.post("/api/auth/verify-otp", json={"phone_number": test_phone, "otp": "333444"})
    assert locked_resp.status_code == 400
    assert "too many" in locked_resp.json()["detail"].lower()


def test_public_registration_cannot_register_admin():
    """Validates that public registration strictly prohibits registering as ADMIN."""
    payload = {
        "phone_number": "+919444444444",
        "password": "StrongPassword123",
        "full_name": "Intruding Admin Attempt",
        "role": "ADMIN",
    }
    resp = client.post("/api/v1/auth/register", json=payload)
    # Blocked by schema validator (422) or router authorization check (403)
    assert resp.status_code in (403, 422)


def _registration_payload(phone: str, role: str = "FARMER") -> dict:
    return {
        "phone_number": phone,
        "password": "SecretPass123",
        "full_name": "Verified Signup",
        "role": role,
        "preferred_language": "ml",
    }


def test_direct_registration_rejected_without_creating_user_or_profile():
    phone = "9876500101"
    db = SessionLocal()
    try:
        profiles_before = db.query(FarmerProfile).count()
    finally:
        db.close()

    response = client.post(
        "/api/v1/auth/register",
        json=_registration_payload(phone),
    )
    assert response.status_code == 400
    assert "verification" in response.json()["detail"].lower()

    db = SessionLocal()
    try:
        assert db.query(User).filter_by(phone_number=normalize_indian_phone(phone)).count() == 0
        assert db.query(FarmerProfile).count() == profiles_before
    finally:
        db.close()


@pytest.mark.parametrize("role", ["FARMER", "BUYER"])
def test_registration_otp_is_bound_consumed_and_preserves_signup_data(monkeypatch, role):
    phone = "9876500102" if role == "FARMER" else "9876500103"
    normalized = normalize_indian_phone(phone)
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "482913")
    request = client.post(
        "/api/v1/auth/register/request-otp",
        json={"phone_number": phone},
    )
    assert request.status_code == 200

    registration = _registration_payload(phone, role)
    login_flow = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": phone, "otp": "482913"},
    )
    assert login_flow.status_code == 400

    wrong_code = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": phone,
            "otp": "000000",
            "flow": "registration",
            "registration": registration,
        },
    )
    assert wrong_code.status_code == 400

    mismatched_details = dict(registration, phone_number="9876500199")
    mismatch = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": phone,
            "otp": "482913",
            "flow": "registration",
            "registration": mismatched_details,
        },
    )
    assert mismatch.status_code == 400

    verified = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": phone,
            "otp": "482913",
            "flow": "registration",
            "registration": registration,
        },
    )
    assert verified.status_code == 200
    data = verified.json()
    assert data["access_token"]
    assert data["refresh_token"]
    assert data["user"]["phone_number"] == normalized
    assert data["user"]["full_name"] == "Verified Signup"
    assert data["user"]["role"] == role
    assert data["user"]["preferred_language"] == "ml"
    assert data["user"]["phone_verified"] is True

    replay = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": phone,
            "otp": "482913",
            "flow": "registration",
            "registration": registration,
        },
    )
    assert replay.status_code == 400

    db = SessionLocal()
    try:
        user = db.query(User).filter_by(phone_number=normalized).one()
        assert user.phone_verified is True
        assert user.hashed_password is not None
        assert (user.profile is not None) is (role == "FARMER")
    finally:
        db.close()


def test_registration_otp_expiry_and_resend_invalidation(monkeypatch):
    phone = "9876500104"
    normalized = normalize_indian_phone(phone)
    codes = iter(["111111", "222222", "333333"])
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: next(codes))

    assert client.post(
        "/api/v1/auth/register/request-otp",
        json={"phone_number": phone},
    ).status_code == 200
    db = SessionLocal()
    try:
        record = (
            db.query(OTPRecord)
            .filter_by(phone_number=normalized, purpose="registration")
            .order_by(OTPRecord.created_at.desc())
            .first()
        )
        record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()

    expired = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": phone,
            "otp": "111111",
            "flow": "registration",
            "registration": _registration_payload(phone),
        },
    )
    assert expired.status_code == 400
    assert "expired" in expired.json()["detail"].lower()

    from app.routers.auth import _otp_requests
    _otp_requests[normalized].clear()
    assert client.post(
        "/api/v1/auth/register/request-otp",
        json={"phone_number": phone},
    ).status_code == 200
    _otp_requests[normalized].clear()
    assert client.post(
        "/api/v1/auth/request-otp",
        json={"phone_number": phone},
    ).status_code == 200

    for code in ("222222", "333333"):
        invalidated = client.post(
            "/api/v1/auth/verify-otp",
            json={
                "phone_number": phone,
                "otp": code,
                "flow": "registration",
                "registration": _registration_payload(phone),
            },
        )
        assert invalidated.status_code == 400

    db = SessionLocal()
    try:
        assert db.query(User).filter_by(phone_number=normalized).count() == 0
    finally:
        db.close()


def test_legacy_account_requires_otp_before_login_and_refresh(monkeypatch):
    from app.core.security import create_access_token, create_refresh_token, get_password_hash

    stored_phone = "98765 00105"
    normalized = normalize_indian_phone(stored_phone)
    db = SessionLocal()
    try:
        legacy = User(
            phone_number=stored_phone,
            hashed_password=get_password_hash("SecretPass123"),
            full_name="Legacy Farmer",
            role=UserRole.FARMER,
            phone_verified=False,
        )
        db.add(legacy)
        db.commit()
        db.refresh(legacy)
        legacy_id = legacy.id
    finally:
        db.close()

    login = client.post(
        "/api/v1/auth/login",
        json={"phone_number": normalized, "password": "SecretPass123"},
    )
    assert login.status_code == 403
    assert "access_token" not in login.json()

    stale_access = create_access_token(subject=legacy_id)
    stale_refresh = create_refresh_token(subject=legacy_id)
    assert client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {stale_access}"},
    ).status_code == 401
    refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": stale_refresh})
    assert refresh.status_code == 401

    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "884422")
    assert client.post(
        "/api/v1/auth/request-otp",
        json={"phone_number": normalized},
    ).status_code == 200
    reverified = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": normalized, "otp": "884422"},
    )
    assert reverified.status_code == 200
    assert reverified.json()["is_new_user"] is False
    assert reverified.json()["user"]["phone_verified"] is True

    password_login = client.post(
        "/api/v1/auth/login",
        json={"phone_number": "09876500105", "password": "SecretPass123"},
    )
    assert password_login.status_code == 200
    assert password_login.json()["access_token"]


def test_registration_rejects_duplicate_phone_in_alternate_format(monkeypatch):
    phone = "9876500106"
    normalized = normalize_indian_phone(phone)
    codes = iter(["121212", "343434"])
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: next(codes))

    assert client.post(
        "/api/v1/auth/register/request-otp",
        json={"phone_number": phone},
    ).status_code == 200
    first = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": phone,
            "otp": "121212",
            "flow": "registration",
            "registration": _registration_payload(phone),
        },
    )
    assert first.status_code == 200

    alternate = "0 98765 00106"
    from app.routers.auth import _otp_requests
    _otp_requests[normalized].clear()
    assert client.post(
        "/api/v1/auth/register/request-otp",
        json={"phone_number": alternate},
    ).status_code == 200
    duplicate = client.post(
        "/api/v1/auth/verify-otp",
        json={
            "phone_number": alternate,
            "otp": "343434",
            "flow": "registration",
            "registration": _registration_payload(alternate),
        },
    )
    assert duplicate.status_code == 409

    db = SessionLocal()
    try:
        assert db.query(User).filter_by(phone_number=normalized).count() == 1
    finally:
        db.close()


def test_otp_response_never_exposes_code():
    """Validates that the OTP code is completely stripped from API response schemas."""
    resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9812345678"})
    assert resp.status_code == 200
    data = resp.json()
    assert "otp_code" not in data
    assert "otp" not in data


def test_failed_sms_delivery_returns_502(monkeypatch):
    """Validates that failed external SMS delivery reports 502 Bad Gateway rather than fake success."""
    class FailingProvider:
        async def send_otp(self, phone: str, otp: str) -> bool:
            return False

    monkeypatch.setattr("app.routers.auth.get_otp_provider", lambda: FailingProvider())
    resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9876543219"})
    assert resp.status_code == 502
    assert "Failed to send verification SMS" in resp.json()["detail"]


def test_dev_otp_provider_rejected_in_production(monkeypatch):
    """Validates that development mock OTP provider is rejected with 500 when running in production."""
    from app.services.otp_provider import DevelopmentOTPProvider

    prev_env = settings.ENVIRONMENT
    settings.ENVIRONMENT = "production"
    try:
        monkeypatch.setattr("app.routers.auth.get_otp_provider", lambda: DevelopmentOTPProvider())
        resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9876543218"})
        assert resp.status_code in (500, 503)
        assert "SMS" in resp.json()["detail"]
    finally:
        settings.ENVIRONMENT = prev_env


def test_developer_auth_authorized_number_succeeds(monkeypatch):
    """Authorized developer number authenticates with TEST_LOGIN_CODE without invoking paid SMS."""
    provider_calls = []
    monkeypatch.setattr("app.routers.auth.get_otp_provider", lambda: provider_calls.append("called"))
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEVELOPER_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_LOGIN_NUMBERS", "9820011223,+919820099887")
    monkeypatch.setattr(settings, "TEST_LOGIN_CODE", "246810")

    req_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9820011223"})
    assert req_resp.status_code == 200
    req_data = req_resp.json()
    assert req_data["status"] == "success"
    assert "246810" not in req_data["message"]
    assert provider_calls == []

    verify_resp = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": "+919820011223", "otp": "246810"},
    )
    assert verify_resp.status_code == 200
    auth_data = verify_resp.json()
    assert auth_data["token_type"] == "bearer"
    assert auth_data["access_token"] != ""
    assert auth_data["refresh_token"] != ""
    assert auth_data["user"]["phone_number"] == "+919820011223"


def test_developer_auth_unauthorized_number_rejected(monkeypatch):
    """Unauthorized number cannot request OTP or authenticate with TEST_LOGIN_CODE or 123456."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEVELOPER_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_LOGIN_NUMBERS", "+919820011223")
    monkeypatch.setattr(settings, "TEST_LOGIN_CODE", "246810")

    req_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9899988877"})
    assert req_resp.status_code == 503

    for candidate in ("246810", "123456"):
        verify_resp = client.post(
            "/api/v1/auth/verify-otp",
            json={"phone_number": "9899988877", "otp": candidate},
        )
        assert verify_resp.status_code == 400


def test_developer_auth_wrong_otp_rejected(monkeypatch):
    """Authorized developer number submitting an incorrect OTP is rejected with 400."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEVELOPER_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_LOGIN_NUMBERS", "+919820011224")
    monkeypatch.setattr(settings, "TEST_LOGIN_CODE", "246810")

    req_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9820011224"})
    assert req_resp.status_code == 200

    wrong_resp = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": "9820011224", "otp": "123456"},
    )
    assert wrong_resp.status_code == 400
    assert "Invalid OTP" in wrong_resp.json()["detail"]


def test_developer_auth_rejected_in_production(monkeypatch):
    """Production configuration refuses DEVELOPER_AUTH_ENABLED and runtime production rejects dev OTP."""
    from app.core.config import Settings
    from app.services.otp_provider import DevelopmentOTPProvider

    with pytest.raises(ValueError, match="DEVELOPER_AUTH_ENABLED"):
        Settings(
            ENVIRONMENT="production",
            DEVELOPER_AUTH_ENABLED=True,
            OTP_PROVIDER="twilio",
            TWILIO_ACCOUNT_SID="test_sid",
            TWILIO_AUTH_TOKEN="test_token",
            CORS_ORIGINS="https://agrykey.web.app",
            SECRET_KEY="x" * 64,
            DATABASE_URL="sqlite:///:memory:",
        )

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "DEVELOPER_AUTH_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_LOGIN_NUMBERS", "+919820011225")
    monkeypatch.setattr(settings, "TEST_LOGIN_CODE", "246810")
    monkeypatch.setattr("app.routers.auth.get_otp_provider", lambda: DevelopmentOTPProvider())

    req_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9820011225"})
    assert req_resp.status_code == 503

    verify_resp = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": "9820011225", "otp": "246810"},
    )
    assert verify_resp.status_code == 400


def test_normal_otp_provider_used_when_developer_auth_disabled(monkeypatch):
    """When developer auth is disabled, real OTP provider flow runs even if test numbers exist."""
    dispatched = []

    class CaptureProvider:
        async def send_otp(self, phone: str, otp: str) -> bool:
            dispatched.append((phone, otp))
            return True

    monkeypatch.setattr("app.routers.auth.get_otp_provider", lambda: CaptureProvider())
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "445566")
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEVELOPER_AUTH_ENABLED", False)
    monkeypatch.setattr(settings, "TEST_LOGIN_NUMBERS", "+919820011226")
    monkeypatch.setattr(settings, "TEST_LOGIN_CODE", "246810")

    req_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": "9820011226"})
    assert req_resp.status_code == 200
    assert dispatched == [("+919820011226", "445566")]

    # Test login code must NOT work when developer auth is disabled
    bad_resp = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": "9820011226", "otp": "246810"},
    )
    assert bad_resp.status_code == 400

    # Normal generated OTP works
    ok_resp = client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": "9820011226", "otp": "445566"},
    )
    assert ok_resp.status_code == 200


def test_verify_otp_per_phone_rate_limit_blocks_excessive_and_new_otp_bypass(monkeypatch):
    """Excessive /verify-otp calls return 429 and requesting new OTP records cannot reset verification limit."""
    monkeypatch.setattr(settings, "OTP_VERIFY_RATE_LIMIT_MAX_ATTEMPTS", 4)
    monkeypatch.setattr(settings, "OTP_VERIFY_RATE_LIMIT_WINDOW_SECONDS", 600)
    monkeypatch.setattr(settings, "OTP_PROVIDER", "development")
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "112233")

    phone = "9820011300"
    assert client.post("/api/v1/auth/request-otp", json={"phone_number": phone}).status_code == 200

    # 3 wrong attempts fail with 400 (within per-phone limit 4)
    for _ in range(3):
        resp = client.post("/api/v1/auth/verify-otp", json={"phone_number": phone, "otp": "999999"})
        assert resp.status_code == 400

    # Requesting a fresh OTP record must NOT reset per-phone verification throttling
    from app.routers.auth import _otp_requests
    _otp_requests.clear()
    assert client.post("/api/v1/auth/request-otp", json={"phone_number": phone}).status_code == 200

    # 4th verify call uses remaining slot (wrong OTP -> 400)
    fourth = client.post("/api/v1/auth/verify-otp", json={"phone_number": phone, "otp": "999999"})
    assert fourth.status_code == 400

    # 5th verify call exceeds max_attempts (4) -> 429 Too Many Requests even with correct OTP
    blocked = client.post("/api/v1/auth/verify-otp", json={"phone_number": phone, "otp": "112233"})
    assert blocked.status_code == 429


def test_verify_otp_rate_limit_resets_after_window_and_isolates_phones(monkeypatch):
    """Per-phone verification rate limits isolate different phones and expire cleanly after window."""
    monkeypatch.setattr(settings, "OTP_VERIFY_RATE_LIMIT_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "OTP_VERIFY_RATE_LIMIT_WINDOW_SECONDS", 60)
    monkeypatch.setattr("app.routers.auth.generate_otp_code", lambda: "665544")

    phone_a = "+919820011301"
    phone_b = "+919820011302"

    assert client.post("/api/v1/auth/request-otp", json={"phone_number": phone_a}).status_code == 200
    assert client.post("/api/v1/auth/request-otp", json={"phone_number": phone_b}).status_code == 200

    # Exhaust phone A verification limit (2 attempts), 3rd gets 429
    for _ in range(2):
        assert client.post("/api/v1/auth/verify-otp", json={"phone_number": phone_a, "otp": "000000"}).status_code == 400
    assert client.post("/api/v1/auth/verify-otp", json={"phone_number": phone_a, "otp": "665544"}).status_code == 429

    # Independent phone B can still verify normally
    ok_b = client.post("/api/v1/auth/verify-otp", json={"phone_number": phone_b, "otp": "665544"})
    assert ok_b.status_code == 200

    # Simulate window expiration for phone A -> verification succeeds again
    from app.routers.auth import _otp_verify_attempts
    expired_ts = datetime.now(timezone.utc) - timedelta(seconds=120)
    _otp_verify_attempts[phone_a].clear()
    _otp_verify_attempts[phone_a].append(expired_ts)
    ok_a = client.post("/api/v1/auth/verify-otp", json={"phone_number": phone_a, "otp": "665544"})
    assert ok_a.status_code == 200


def test_request_otp_rate_limiting_preserved(monkeypatch):
    """Existing /request-otp cooldown and rolling-window rate limiting returns HTTP 429."""
    monkeypatch.setattr(settings, "OTP_PROVIDER", "twilio")

    class AlwaysTrueProvider:
        async def send_otp(self, phone: str, otp: str) -> bool:
            return True

    monkeypatch.setattr("app.routers.auth.get_otp_provider", lambda: AlwaysTrueProvider())

    phone = "+919820011303"
    assert client.post("/api/v1/auth/request-otp", json={"phone_number": phone}).status_code == 200
    # Immediate second request hits 60s cooldown -> 429
    cooldown_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": phone})
    assert cooldown_resp.status_code == 429

    # 3 aged requests within 10m window hit _OTP_REQUEST_LIMIT -> 429
    from app.routers.auth import _otp_requests
    _otp_requests[phone].clear()
    now = datetime.now(timezone.utc)
    _otp_requests[phone].extend([
        now - timedelta(minutes=8),
        now - timedelta(minutes=6),
        now - timedelta(minutes=2),
    ])
    limit_resp = client.post("/api/v1/auth/request-otp", json={"phone_number": phone})
    assert limit_resp.status_code == 429


def test_hmac_otp_hash_verification_and_phone_separation():
    """HMAC-SHA256 OTP hashes verify matching codes, enforce phone normalization/separation, and reject legacy hashes."""
    import hashlib
    from app.utils.phone import hash_otp, verify_otp_hash

    secret = "unit-test-hmac-secret-key-minimum-32-chars"
    digest = hash_otp("9876543210", "519283", secret)
    assert len(digest) == 64

    # Equivalent formatted phone succeeds
    assert verify_otp_hash("+91 98765 43210", "519283", secret, digest) is True
    # Wrong OTP fails
    assert verify_otp_hash("+919876543210", "000000", secret, digest) is False
    # Wrong secret fails
    assert verify_otp_hash("+919876543210", "519283", "different-secret", digest) is False
    # Different phone number fails even with identical OTP
    assert verify_otp_hash("+919876543219", "519283", secret, digest) is False
    # Legacy plain SHA-256 format is rejected cleanly
    legacy_digest = hashlib.sha256(f"+919876543210:519283:{secret}".encode("utf-8")).hexdigest()
    assert legacy_digest != digest
    assert verify_otp_hash("+919876543210", "519283", secret, legacy_digest) is False
