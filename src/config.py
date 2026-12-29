from enum import Enum
from copy import deepcopy
import os
from pathlib import Path
from typing import Dict, Literal, Optional, Type, TypeVar
from pydantic import BaseModel, Field, field_validator, model_validator
import yaml

from utils.bundle_dir import BUNDLE_DIR

T = TypeVar("T", bound="Settings")


class TargetSystem(str, Enum):
    CDS = "CDS"
    FARMAX = "Farmax"

class ReconciliationConfig(BaseModel):
    """
    Configuration settings for the ReconciliationService.
    Controls synchronization intervals and cache coherency rules.
    """
    merchant_id: Optional[str] = None
    branch_id: Optional[str] = None
    merchant_timezone: Optional[str] = None
    enabled: bool = Field(
        default=True,
        description=("Master switch to enable/disable the "
                    "automatic background reconciliation loop.")
    )

    sync_interval_ms: int = Field(
        default=60_000,  # 1 Minute
        description="Time in milliseconds between automatic reconciliation cycles."
    )

    cooldown_seconds: float = Field(
        default=45.0,
        description=(
            "Grace period (in seconds) to ignore an Order ID after receiving a "
            "WebSocket event for it. Prevents race conditions between real-time "
            "pushes and the polling reconciler."
        )
    )

    retry_reconciliation_enabled: bool = Field(
        default=True,
        description="Enable reconciliation check before retrying failed delivery requests"
    )

    retry_reconciliation_delay_seconds: float = Field(
        default=3.0,
        ge=0.0,
        description="Delay in seconds before performing reconciliation check after timeout"
    )

    retry_reconciliation_max_attempts: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Maximum number of reconciliation checks per retry cycle"
    )

    retry_reconciliation_time_window_seconds: float = Field(
        default=300.0,
        ge=60.0,
        description="Time window in seconds to look back when searching for deliveries by metadata"
    )

    @field_validator('sync_interval_ms')
    def interval_must_be_reasonable(cls, v):
        if v < 1000:
            raise ValueError('Sync interval must be at least 1000ms (1 second)')
        return v

    @field_validator('cooldown_seconds')
    def cooldown_must_be_positive(cls, v):
        if v < 0:
            raise ValueError('Cooldown seconds must be non-negative')
        return v

    @field_validator('retry_reconciliation_delay_seconds')
    def delay_must_be_non_negative(cls, v):
        if v < 0:
            raise ValueError('Retry reconciliation delay seconds must be non-negative')
        return v

    @field_validator('retry_reconciliation_max_attempts')
    def max_attempts_must_be_reasonable(cls, v):
        if v < 1 or v > 5:
            raise ValueError('Retry reconciliation max attempts must be between 1 and 5')
        return v

    @field_validator('retry_reconciliation_time_window_seconds')
    def time_window_must_be_reasonable(cls, v):
        if v < 60:
            raise ValueError('Retry reconciliation time window must be at least 60 seconds')
        return v

    @model_validator(mode='after')
    def disable_retry_if_master_disabled(self) -> "ReconciliationConfig":
        # Check master switch
        if not self.enabled and self.retry_reconciliation_enabled:
            self.retry_reconciliation_enabled = False
        return self

class FarmaxConfig(BaseModel):
    dispatch_diagnostics: bool = False
    checkout_warning_minutes: int = Field(default=30, ge=1, le=10080)
    host: str = Field(..., description="Address that host the Firebird.")
    file: str = Field(..., description="Firebird database file.")
    user: str = Field(..., description="Firebird user.")
    password: str = Field(..., description="Firebird password.")
    timezone: str = Field(default="America/Sao_Paulo", description="IANA timezone used by this Farmax database.")


class NativeApiConfig(BaseModel):
    merchant_id: str
    connection_id: str
    timezone: str
    reconcile_interval_ms: int = Field(default=15000, ge=1000)
    correction_web_url: str = "https://velide.com.br"

    @field_validator("correction_web_url")
    @classmethod
    def correction_origin(cls, value):
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("Informe a origem HTTPS do Velide.")
        return value.rstrip("/")

    @field_validator("merchant_id", "connection_id")
    @classmethod
    def valid_uuid(cls, value):
        import uuid
        return str(uuid.UUID(value))

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        import pytz
        pytz.timezone(value)
        return value


class ApiConfig(BaseModel):
    native: Optional[NativeApiConfig] = None
    source_timezone: Optional[str] = None
    velide_server: str = Field(description="API URL to make requests to.")
    use_neighbourhood: bool = Field(
        default=False, description="Enables sending neighbourhood details."
    )
    use_ssl: bool = Field(
        default=True, description="Enables SSL verification on API requests."
    )
    timeout: float = Field(default=15.0, description="API requests timeout.")

    add_delivery_max_retries: int = Field(
        default=4,
        ge=0,
        le=10,
        description="Max total attempts for add_delivery (1 = no retry)."
    )
    add_delivery_initial_delay: float = Field(
        default=2.0,
        ge=0,
        description="Seconds to wait before first retry for add_delivery."
    )
    add_delivery_backoff_factor: float = Field(
        default=2.0,
        ge=1.0,
        description="Exponential backoff multiplier for add_delivery retries."
    )
    add_delivery_idempotency_enabled: bool = Field(
        default=True,
        description="Send an idempotencyKey when adding deliveries."
    )

    velide_websockets_server: str = Field(
        description="Websockets server to receive updates from."
    )

    @model_validator(mode="after")
    def native_endpoint(self):
        if self.native and not self.velide_server.rstrip("/").endswith("/graphql"):
            raise ValueError("Native API endpoint must end in /graphql")
        return self


class AuthenticationConfig(BaseModel):
    """
    A model to hold essential details for OAuth 2.0 and OIDC authentication flows.
    """

    domain: str = Field(
        ...,
        description="The domain of your authorization server. " \
        "This is the endpoint that will handle authentication.",
        examples=["your-tenant.auth0.com"],
    )

    client_id: str = Field(
        ...,
        description="The unique public identifier for your application, " \
        "assigned by the authorization server.",
    )

    scope: str = Field(
        ...,
        description="A space-separated list of permissions (scopes) " \
        "that the application is requesting.",
        examples=["openid profile email read:messages"],
    )

    audience: str = Field(
        ...,
        description="The unique identifier for the API that " \
        "your application wants to access (the resource server).",
    )


class BackendProfile(BaseModel):
    """Installation-owned state for one API; never share journals or tokens."""
    auth: AuthenticationConfig
    api: ApiConfig
    sqlite_path: str
    token_path: str


class Settings(BaseModel):
    onboarding: Optional[str] = None
    native_recovery_required: bool = False
    installation_id: Optional[str] = None

    @field_validator("installation_id")
    @classmethod
    def valid_installation_id(cls, value):
        if value is not None:
            import uuid
            return str(uuid.UUID(value))
        return None
    target_system: TargetSystem = Field(
        default=TargetSystem.FARMAX, description="Application to integrate with."
    )
    auth: Optional[AuthenticationConfig] = None
    api: Optional[ApiConfig] = None
    farmax: Optional[FarmaxConfig] = None
    reconciliation: ReconciliationConfig = Field(
        default_factory=ReconciliationConfig,
        description="Settings for the reconciliation service."
    )
    sqlite_path: str = Field(
        default="resources/velide.db",
        description="Relative path to SQLite database file.",
    )
    token_path: Optional[str] = None
    backend_profiles: Dict[str, BackendProfile] = Field(default_factory=dict)
    active_backend: Optional[str] = None
    backend_ownership_path: Optional[str] = None
    backend_ownership_id: Optional[str] = None
    sqlite_days_retention: int = Field(
        default=30,
        description=(
            "How many days will deliveries data last "
            "until it is cleaned by the Daily Cleanup Service."
        )
    )
    folder_to_watch: Optional[str] = Field(
        default=None, description="Used to listen for new files when using CDS."
    )
    cds_receipt_encoding: Literal["windows-1252", "cp850"] = Field(
        default="windows-1252",
        description="Confirmed code page for this CDS source. Select before binding the installation.",
    )

    @model_validator(mode="after")
    def matching_source_timezone(self):
        if self.onboarding is not None:
            if self.onboarding != "native_required" or self.backend_profiles or self.api or self.auth:
                raise ValueError("Native setup marker cannot coexist with an installed connection")
            return self
        if self.auth is None or self.api is None:
            raise ValueError("Installed configuration requires auth and api; restore the configuration backup")
        if self.backend_profiles:
            if set(self.backend_profiles) - {"legacy", "native"} or self.active_backend not in self.backend_profiles:
                raise ValueError("Select a configured legacy/native backend profile")
            databases, tokens = set(), set()
            for name, profile in self.backend_profiles.items():
                if bool(profile.api.native) != (name == "native"):
                    raise ValueError("Backend profile name does not match its API contract")
                database = os.path.normcase(os.path.abspath(profile.sqlite_path))
                token = os.path.normcase(os.path.abspath(profile.token_path))
                if database in databases or token in tokens or database == token:
                    raise ValueError("Backend profiles must have separate databases and token caches")
                databases.add(database)
                tokens.add(token)
                if self.target_system == TargetSystem.FARMAX and self.farmax and profile.api.native and self.farmax.timezone != profile.api.native.timezone:
                    raise ValueError("Farmax and native merchant timezones must agree")
            if databases & tokens:
                raise ValueError("Token paths cannot point at backend databases")
            selected = self.backend_profiles[self.active_backend]
            self.auth, self.api = selected.auth, selected.api
            self.sqlite_path, self.token_path = selected.sqlite_path, selected.token_path
        if self.target_system == TargetSystem.FARMAX and self.api.native and self.farmax and self.farmax.timezone != self.api.native.timezone:
            raise ValueError("Farmax and native merchant timezones must agree")
        return self

    def for_backend(self, name):
        """A nonrecursive service configuration; the ERP source stays unchanged."""
        profile = self.backend_profiles[name]
        return self.model_copy(deep=True, update={
            "auth": profile.auth.model_copy(deep=True), "api": profile.api.model_copy(deep=True),
            "sqlite_path": profile.sqlite_path, "token_path": profile.token_path,
            "backend_profiles": {}, "active_backend": name,
        })

    @classmethod
    def from_yaml(cls: Type[T], path: str) -> T:
        """
        Loads configuration from a YAML file.

        Args:
            path: The path to the YAML configuration file.

        Returns:
            An instance of the AppConfig class.
        """
        config_path = Path(path)
        if not config_path.is_file():
            raise FileNotFoundError(f"Arquivo de configuração não encontrado: {path}")

        with open(config_path, "r", encoding="utf-8") as f:
            # Load YAML file into a Python dictionary
            config_data = yaml.safe_load(f)
            if not isinstance(config_data, dict):
                raise TypeError(
                    "Não foi possível converter o conteúdo do arquivo de configuração."
                )

            # Create an instance of the class (cls) using the loaded data
            return cls(**config_data)


def install_effective_settings(current, effective):
    """Refresh pre-imported config references before constructing any services/UI."""
    for name in Settings.model_fields:
        setattr(current, name, deepcopy(getattr(effective, name)))
    return current


def native_upgrade_document(document, patch, sqlite_path):
    """Apply only server-owned cutover settings to the original YAML document.

    Do not round-trip through model_dump(): that drops unknown installation
    settings and materializes defaults over the operator's original choices.
    The caller publishes the returned document only after migrating a DB copy.
    """
    if not isinstance(patch, dict) or set(patch) - {"api", "auth"}:
        raise ValueError("Cutover may change only native API/auth configuration")
    api = patch.get("api", {})
    allowed = {"native", "velide_server", "velide_websockets_server", "source_timezone", "use_ssl"}
    if not isinstance(api, dict) or set(api) - allowed:
        raise ValueError("Cutover cannot override local API preferences or retries")
    if not all(api.get(key) for key in ("native", "velide_server", "velide_websockets_server")):
        raise ValueError("Authoritative native endpoints and merchant/connection settings are required")
    if "use_ssl" in api and api["use_ssl"] is not True:
        raise ValueError("Native cutover cannot disable TLS verification")
    result = deepcopy(document)
    result["api"].update(deepcopy(api))
    if "auth" in patch:
        # An omitted auth section retains the installed issuer/client/audience.
        # A changed one must be complete, never filled from example deployment values.
        AuthenticationConfig.model_validate(patch["auth"])
        result["auth"] = deepcopy(patch["auth"])
    result["sqlite_path"] = str(sqlite_path)
    Settings.model_validate(result)
    return result


config_path = os.environ.get(
    "VELIDE_CONFIG_PATH", os.path.join(BUNDLE_DIR, "resources", "config.yml")
)
config = Settings.from_yaml(config_path)
