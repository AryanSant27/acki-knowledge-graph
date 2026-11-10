from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ACKI_")

    db_path: Path = Path.home() / ".acki" / "acki.db"
    extractor_model: str = "haiku"
    review_enabled: bool = False
    auto_approve_threshold: float = 0.85
    token_budget: int = 4000
    max_chunk_chars: int = 24000
    max_supersession_pairs: int = 5
    min_quote_chars: int = 12
    review_max_per_pass: int = 50
    # Where Claude Code keeps transcripts (<dir>/<project>/<session_id>.jsonl); env ACKI_CLAUDE_PROJECTS_DIR.
    claude_projects_dir: Path = Path.home() / ".claude" / "projects"


def get_settings() -> Settings:
    return Settings()
