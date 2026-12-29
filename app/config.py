"""Environment configuration. Values in a local .env never override real environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


@dataclass(frozen=True)
class Config:
    apollo_api_key: str
    google_client_id: str
    google_client_secret: str
    google_refresh_token: str
    app_password: str
    session_secret: str
    operator_email: str
    data_dir: Path
    cookie_secure: bool
    install_credit_cap: int
    heartbeat_url: str = ""
    app_url: str = ""
    sender_name: str = ""
    sender_email: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "leads.db"

    @property
    def mail_configured(self) -> bool:
        return all((self.google_client_id, self.google_client_secret, self.google_refresh_token))


def load_config() -> Config:
    load_dotenv()
    env = os.environ.get
    data_dir = Path(env("DATA_DIR", str(ROOT / "data")))
    if env("RAILWAY_ENVIRONMENT") and env("RAILWAY_VOLUME_MOUNT_PATH") != str(data_dir):
        # Without a volume every redeploy forgets who was already paid for and emailed.
        raise RuntimeError(f"attach a Railway volume mounted at {data_dir}")
    return Config(
        apollo_api_key=env("APOLLO_API_KEY", ""),
        google_client_id=env("GOOGLE_CLIENT_ID", ""),
        google_client_secret=env("GOOGLE_CLIENT_SECRET", ""),
        google_refresh_token=env("GOOGLE_REFRESH_TOKEN", ""),
        app_password=env("APP_PASSWORD", ""),
        session_secret=env("SESSION_SECRET", ""),
        operator_email=env("OPERATOR_EMAIL", ""),
        data_dir=data_dir,
        cookie_secure=env("COOKIE_SECURE", "true").lower() != "false",
        # Hard ceiling on credits this app may spend per Apollo cycle; only changeable in the environment.
        install_credit_cap=int(env("INSTALL_CREDIT_CAP", "1000")),
        heartbeat_url=env("HEARTBEAT_URL", ""),
        # Signs the lead email; the address is also where recipients ask for the password.
        sender_name=env("SENDER_NAME", ""),
        sender_email=env("SENDER_EMAIL", ""),
        # Where the button in emails points. Railway sets RAILWAY_PUBLIC_DOMAIN itself.
        app_url=env("APP_URL") or (f"https://{env('RAILWAY_PUBLIC_DOMAIN')}" if env("RAILWAY_PUBLIC_DOMAIN") else ""),
    )
