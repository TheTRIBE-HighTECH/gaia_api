"""config/settings.py — Configuração central"""
import os
import logging
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

def setup_logging(level="INFO"):
    fmt = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), format=fmt)
    return logging.getLogger("envmon")

logger = setup_logging(os.getenv("LOG_LEVEL", "INFO"))

ENV    = os.getenv("ENV", "local")
IS_GCP = os.getenv("K_SERVICE") is not None

@dataclass
class DBConfig:
    sqlite_path:    str = field(default_factory=lambda: os.getenv("SQLITE_PATH", "envmon.db"))
    db_user:        str = field(default_factory=lambda: os.getenv("DB_USER", "envmon"))
    db_pass:        str = field(default_factory=lambda: os.getenv("DB_PASS", ""))
    db_name:        str = field(default_factory=lambda: os.getenv("DB_NAME", "envmon"))
    db_host:        str = field(default_factory=lambda: os.getenv("DB_HOST", "127.0.0.1"))
    db_port:        int = field(default_factory=lambda: int(os.getenv("DB_PORT", "5432")))
    cloud_sql_conn: str = field(default_factory=lambda: os.getenv("CLOUD_SQL_CONNECTION_NAME", ""))
    backend:        str = field(default_factory=lambda: os.getenv("DB_BACKEND", "auto"))
    database_url:   str = field(default_factory=lambda: os.getenv("DATABASE_URL", ""))

    @property
    def use_postgres(self) -> bool:
        backend = self.backend.strip().lower()
        if backend not in ("auto", "sqlite", "postgres", "postgresql"):
            raise ValueError("DB_BACKEND deve ser auto, sqlite ou postgresql")
        if backend != "auto":
            return backend != "sqlite"
        return bool(self.database_url or self.cloud_sql_conn) or IS_GCP or ENV.lower() in ("staging", "production")

    @property
    def postgres_url(self) -> str:
        if self.database_url:
            driver, separator, address = self.database_url.partition("://")
            if separator and driver in ("postgres", "postgresql"):
                return f"postgresql+psycopg2://{address}"
            return self.database_url
        user = quote(self.db_user, safe="")
        password = quote(self.db_pass, safe="")
        database = quote(self.db_name, safe="")
        credentials = f"postgresql+psycopg2://{user}:{password}@"
        if self.cloud_sql_conn:
            socket = urlencode({"host": f"/cloudsql/{self.cloud_sql_conn}"})
            return f"{credentials}/{database}?{socket}"
        host = self.db_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{credentials}{host}:{self.db_port}/{database}"

@dataclass
class APIConfig:
    nasa_api_key:    str = os.getenv("NASA_API_KEY", "DEMO_KEY")
    nasa_firms_key:  str = os.getenv("NASA_FIRMS_KEY", "")
    inpe_base_url:   str = "https://terrabrasilis.dpi.inpe.br"
    deter_layer:     str = os.getenv("DETER_WFS_LAYER", "deter-amz:deter_amz")
    prodes_layer:    str = "prodes-amazon-nb:yearly_deforestation_biome"
    request_timeout: int = int(os.getenv("REQUEST_TIMEOUT", "30"))
    batch_size:      int = int(os.getenv("BATCH_SIZE", "500"))

@dataclass
class GCPConfig:
    project_id:   str = os.getenv("GCP_PROJECT_ID", "gaiamother")
    region:       str = os.getenv("GCP_REGION", "southamerica-east1")
    gcs_bucket:   str = os.getenv("GCS_BUCKET", "envmon-data")
    pubsub_topic: str = os.getenv("PUBSUB_TOPIC", "envmon-alerts")

@dataclass
class SystemConfig:
    db:  DBConfig  = field(default_factory=DBConfig)
    api: APIConfig = field(default_factory=APIConfig)
    gcp: GCPConfig = field(default_factory=GCPConfig)
    risk_critical_threshold: float = 0.75
    risk_high_threshold:     float = 0.55
    hurst_memory_threshold:  float = 0.60
    fractal_r2_threshold:    float = 0.40
    min_area_alert_ha:       float = 3.0

config = SystemConfig()


# Horário civil de Brasília, inclusive para o agendador local.
POLITICO_CRON = {
    key: os.getenv("POLITICO_CRON_" + key.upper(), cron)
    for key, cron in {
        "embargos": "0 1 * * 0", "deter": "0 3 * * *",
        "cnpj": "0 1 5 * *", "tse_doacoes": "0 1 9 * *",
        "camara": "0 2 * * 1", "senado": "0 3 * * 1", "votacoes": "0 5 * * *",
    }.items()
}
POLITICO_TTL = {
    key: int(os.getenv("POLITICO_TTL_HORAS_" + key.upper(), hours))
    for key, hours in dict(embargos=192, deter=48, imoveis=192, cnpj=840,
                           tse_doacoes=840, camara=192, senado=192, votacoes=48).items()
}
POLITICO_FALHAS = int(os.getenv("POLITICO_FALHAS", "3"))
