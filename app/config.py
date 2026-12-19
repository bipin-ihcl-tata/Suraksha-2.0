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
    )
