from urllib.parse import quote

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings


def test_missing_credentials_fail_without_exposing_input(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None)


def test_connection_url_preserves_password_and_channel_binding():
    password = "local@password:/?#%"
    encoded_password = quote(password, safe="")
    settings = Settings(
        _env_file=None,
        database_url=(
            f"postgresql://user:{encoded_password}@db/name?sslmode=require&channel_binding=require"
        ),
    )
    url = settings.database_connection_url()
    assert url.password == password
    assert url.drivername == "postgresql+psycopg"
    assert url.query == {"sslmode": "require", "channel_binding": "require"}
    assert password not in repr(settings)
    assert password not in str(url)


@pytest.mark.parametrize("value", ["not-a-url", "sqlite:///local.db", "postgresql://user@/name"])
def test_invalid_database_url_is_rejected_and_hidden(value):
    database_url = SecretStr(value)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, database_url=database_url)
    assert value not in str(error.value)


@pytest.mark.parametrize("value", [0, -1, 31])
def test_readiness_timeout_is_bounded(value):
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql://user:test@db/name",
            database_timeout_seconds=value,
        )


@pytest.mark.parametrize(
    "issuer",
    [
        "http://auth.example",
        "https://user:pass@auth.example",
        "https://auth.example/path",
        "https://auth.example?key=secret",
    ],
)
def test_invalid_clerk_issuer_rejected(issuer):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="postgresql://user:test@db/name", clerk_issuer=issuer)


def test_production_requires_authentication_configuration():
    with pytest.raises(ValidationError, match="CLERK_ISSUER is required"):
        Settings(
            _env_file=None, database_url="postgresql://user:test@db/name", app_env="production"
        )


@pytest.mark.parametrize("value", [None, ""])
def test_production_requires_clerk_secret_key(value):
    settings_values = {
        "_env_file": None,
        "database_url": "postgresql://user:test@db/name",
        "app_env": "production",
        "clerk_issuer": "https://kinetix-test.clerk.accounts.dev",
        "clerk_secret_key": value,
    }
    with pytest.raises(ValidationError, match="CLERK_SECRET_KEY is required"):
        Settings(**settings_values)


def test_clerk_secret_is_hidden():
    secret = "sk_test_backend_only"
    settings = Settings(
        _env_file=None, database_url="postgresql://user:test@db/name", clerk_secret_key=secret
    )
    assert secret not in repr(settings)
    assert settings.clerk_secret_key.get_secret_value() == secret


def test_max_image_upload_mb_defaults_and_bounds():
    default_settings = Settings(_env_file=None, database_url="postgresql://user:test@db/name")
    assert default_settings.max_image_upload_mb == 5
    assert default_settings.max_image_upload_bytes == 5 * 1024 * 1024

    custom_settings = Settings(
        _env_file=None,
        database_url="postgresql://user:test@db/name",
        max_image_upload_mb=10,
    )
    assert custom_settings.max_image_upload_bytes == 10 * 1024 * 1024

    for invalid in (0, -1, 51):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                database_url="postgresql://user:test@db/name",
                max_image_upload_mb=invalid,
            )


def test_subscription_settings_defaults_and_bounds():
    from decimal import Decimal

    defaults = Settings(_env_file=None, database_url="postgresql://user:test@db/name")
    assert defaults.free_form_checks_per_30_days == 3
    assert defaults.free_agent_answers_lifetime == 1
    assert defaults.premium_price_eur == Decimal("4.99")

    custom = Settings(
        _env_file=None,
        database_url="postgresql://user:test@db/name",
        free_form_checks_per_30_days=0,
        free_agent_answers_lifetime=999,
        premium_price_eur=Decimal("12.50"),
    )
    assert custom.free_form_checks_per_30_days == 0
    assert custom.free_agent_answers_lifetime == 999
    assert custom.premium_price_eur == Decimal("12.50")

    for field, invalid_values in (
        ("free_form_checks_per_30_days", (-1, 1000)),
        ("free_agent_answers_lifetime", (-1, 1000)),
        (
            "premium_price_eur",
            (Decimal("0"), Decimal("-1.00"), Decimal("10000.00"), Decimal("4.999")),
        ),
    ):
        for invalid in invalid_values:
            with pytest.raises(ValidationError):
                Settings(
                    _env_file=None,
                    database_url="postgresql://user:test@db/name",
                    **{field: invalid},
                )
