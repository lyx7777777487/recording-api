from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", allow_inf_nan=False)

    data_dir: Path = Path("data")
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = Field("qwen2.5:1.5b", min_length=1)
    llm_timeout: float = Field(120, gt=0)

    concurrency: int = Field(3, ge=1, le=16)
    poll_interval: float = Field(0.25, gt=0)
    max_retries: int = Field(3, ge=0, le=3)
    retry_base_seconds: float = Field(1, gt=0)
    asr_failure_rate: float = Field(0.2, ge=0, le=1)
