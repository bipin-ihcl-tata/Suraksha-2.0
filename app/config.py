import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv

load_dotenv()

REQUIRED_VARS = (
    "TENANT_ID",
    "CLIENT_ID",
    "CLIENT_SECRET",
    "SITE_HOSTNAME",
    "SITE_PATH",
    "TARGET_LIBRARY",
    "TARGET_FOLDER",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_API_VERSION",
    "AZURE_OPENAI_DEPLOYMENT_NAME",
)


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    client_id: str
    client_secret: str
    graph_base: str
    site_hostname: str
    site_path: str
    target_library: str
    target_folder: str
    cache_ttl_seconds: int
    azure_openai_endpoint: str
    azure_openai_api_key: str
    azure_openai_api_version: str
    azure_openai_deployment_name: str
    plan_store_dir: str
    plan_confidence_min: float
    timezone: str
    profile_sample_rows: int
    profile_distinct_max: int
    mask_names_in_profile: bool
    narrative_llm: bool
    admin_api_key: str


def _bool_env(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


@lru_cache
def get_settings() -> Settings:
    missing = [name for name in REQUIRED_VARS if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            "Check the .env file."
        )
    return Settings(
        tenant_id=os.environ["TENANT_ID"],
        client_id=os.environ["CLIENT_ID"],
        client_secret=os.environ["CLIENT_SECRET"],
        graph_base=os.environ.get("GRAPH", "https://graph.microsoft.com/v1.0"),
        site_hostname=os.environ["SITE_HOSTNAME"],
        site_path=os.environ["SITE_PATH"],
        target_library=os.environ["TARGET_LIBRARY"],
        target_folder=os.environ["TARGET_FOLDER"],
        cache_ttl_seconds=int(os.environ.get("CACHE_TTL_SECONDS", "300")),
        azure_openai_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
        azure_openai_api_key=os.environ["AZURE_OPENAI_API_KEY"],
        azure_openai_api_version=os.environ["AZURE_OPENAI_API_VERSION"],
        azure_openai_deployment_name=os.environ["AZURE_OPENAI_DEPLOYMENT_NAME"],
        plan_store_dir=os.environ.get("PLAN_STORE_DIR", "./plans"),
        plan_confidence_min=float(os.environ.get("PLAN_CONFIDENCE_MIN", "0.85")),
        timezone=os.environ.get("TIMEZONE", "Asia/Kolkata"),
        profile_sample_rows=int(os.environ.get("PROFILE_SAMPLE_ROWS", "5")),
        profile_distinct_max=int(os.environ.get("PROFILE_DISTINCT_MAX", "30")),
        mask_names_in_profile=_bool_env("MASK_NAMES_IN_PROFILE"),
        narrative_llm=_bool_env("NARRATIVE_LLM"),
        admin_api_key=os.environ.get("ADMIN_API_KEY", ""),
    )
