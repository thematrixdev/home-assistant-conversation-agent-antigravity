"""Constants for the Antigravity Conversation integration."""

from __future__ import annotations

DOMAIN = "agy_conversation"

CONF_BASE_URL = "base_url"
CONF_API_TOKEN = "api_token"
CONF_MODEL = "model"
CONF_EFFORT = "effort"
CONF_TIMEOUT = "timeout"
CONF_SYSTEM_PROMPT = "system_prompt"
CONF_REQUIRE_ADMIN = "require_admin"
CONF_ALLOW_LOCAL_SATELLITES = "allow_local_satellites"

DEFAULT_NAME = "Antigravity Conversation"
DEFAULT_BASE_URL = "http://127.0.0.1:8788"
DEFAULT_MODEL = "gemini-helium"
DEFAULT_EFFORT = "low"
DEFAULT_TIMEOUT = 90
DEFAULT_REQUIRE_ADMIN = True
DEFAULT_ALLOW_LOCAL_SATELLITES = True
DEFAULT_SYSTEM_PROMPT = (
    "You are a concise Home Assistant voice assistant. "
    "Reply naturally for speech without Markdown, bullets, or tables."
)

EFFORT_OPTIONS = [
    "low",
    "medium",
    "high",
    "xhigh",
]

MAX_TRACKED_SESSIONS = 200
