"""Configuration for the localkpay sandbox server."""

from __future__ import annotations

from pydantic import BaseModel, Field


class SandboxConfig(BaseModel):
    """Runtime configuration for localkpay."""

    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8787)
    db_path: str = Field(default=":memory:")
    webhook_url: str | None = Field(default=None)
    auto_webhook: bool = Field(default=False)
    toss_secret_key: str = Field(default="test_sk_localkpay")
    portone_api_secret: str = Field(default="test_portone_secret_localkpay")
    kakaopay_secret_key: str = Field(default="test_kakaopay_secret_localkpay")
    naverpay_client_id: str = Field(default="test_npay_client_id")
    naverpay_client_secret: str = Field(default="test_npay_client_secret")
    nicepay_client_id: str = Field(default="S2_test_nicepay_client")
    nicepay_secret_key: str = Field(default="test_nicepay_secret_localkpay")
    # base64("test_webhook_secret_localkpay") with Standard Webhooks whsec_ prefix
    webhook_secret: str = Field(default="whsec_dGVzdF93ZWJob29rX3NlY3JldF9sb2NhbGtwYXk=")
    # base64("old_webhook_secret_localkpay") for secret-rotation tests
    previous_webhook_secret: str = Field(default="whsec_b2xkX3dlYmhvb2tfc2VjcmV0X2xvY2Fsa3BheQ==")
    allow_unseeded_toss_confirm: bool = Field(default=True)
    cors_origins: list[str] = Field(default_factory=list)
    webhook_allowed_hosts: list[str] = Field(default_factory=list)

    @property
    def normalized_db_path(self) -> str:
        """Normalize 'memory' alias to SQLite ':memory:'."""
        if self.db_path.strip().lower() in {"memory", ":memory:", ""}:
            return ":memory:"
        return self.db_path

    @property
    def base_url(self) -> str:
        """Default base URL for local mock links."""
        return f"http://{self.host}:{self.port}"
