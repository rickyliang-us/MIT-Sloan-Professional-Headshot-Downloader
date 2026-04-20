from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    model_config = {"env_prefix": "POLYCLAW_"}

    shootproof_default_email: str = ""
    shootproof_job_ttl_seconds: int = 3600
    shootproof_max_concurrent_jobs: int = 2


settings = Settings()
