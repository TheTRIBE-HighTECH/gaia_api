"""config/settings.py — Configuração central"""
import os
import logging
from dataclasses import dataclass, field

def setup_logging(level="INFO"):
    fmt = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), format=fmt)
    return logging.getLogger("envmon")

logger = setup_logging(os.getenv("LOG_LEVEL", "INFO"))

ENV    = os.getenv("ENV", "local")
IS_GCP = os.getenv("K_SERVICE") is not None

@dataclass
class DBConfig:
    sqlite_path:    str = os.getenv("SQLITE_PATH", "envmon.db")
    db_user:        str = os.getenv("DB_USER", "envmon")
    db_pass:        str = os.getenv("DB_PASS", "")
    db_name:        str = os.getenv("DB_NAME", "envmon")
    db_host:        str = os.getenv("DB_HOST", "127.0.0.1")
    db_port:        int = int(os.getenv("DB_PORT", "5432"))
    cloud_sql_conn: str = os.getenv("CLOUD_SQL_CONNECTION_NAME", "")

    @property
    def use_postgres(self):
        return IS_GCP or ENV in ("staging", "production")

    @property
    def postgres_url(self):
        if self.cloud_sql_conn and IS_GCP:
            socket = f"/cloudsql/{self.cloud_sql_conn}"
            return f"postgresql+psycopg2://{self.db_user}:{self.db_pass}@/{self.db_name}?host={socket}"
        return f"postgresql+psycopg2://{self.db_user}:{self.db_pass}@{self.db_host}:{self.db_port}/{self.db_name}"

@dataclass
class APIConfig:
    nasa_api_key:    str = os.getenv("NASA_API_KEY", "DEMO_KEY")
    nasa_firms_key:  str = os.getenv("NASA_FIRMS_KEY", "")
    inpe_base_url:   str = "https://terrabrasilis.dpi.inpe.br"
    deter_layer:     str = "deter-amz:deter_public"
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
