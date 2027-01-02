import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

# Docker passes backend/.env as environment variables, so what was saved from the page has to win over them.
if os.getenv("LLM_SETTINGS_PATH"):
    load_dotenv(os.environ["LLM_SETTINGS_PATH"], override=True)
