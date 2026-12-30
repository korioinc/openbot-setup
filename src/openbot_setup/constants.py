from __future__ import annotations

import re

MANAGED_EXPORT_FILES = (
    "channels.json",
    "mcp.json",
    "server.json",
    "settings.json",
    "vault.json",
    "workflows.json",
)

AGENTS_DIRNAME = "agents"
AGENT_METADATA_FILENAME = "metadata.json"
AGENT_INSTRUCTIONS_FILENAME = "AGENTS.md"
AGENT_INSTRUCTION_FILENAMES = ("AGENTS.md", "CLAUDE.md")
LEGACY_AGENTS_FILENAME = "agents.json"
MAX_AGENT_INSTRUCTIONS_CHARS = 32000
MAX_AGENT_KEY_LENGTH = 128

OPENBOT_DB_FILENAME = "openbot.db"
VAULT_FILENAME = "openbot-vault-v1.json"
CUSTOM_PROVIDERS_FILENAME = "openbot-custom-providers-v1.json"
CUSTOM_AGENTS_FILENAME = "custom-agents.json"
SIDEBAR_LAYOUT_FILENAME = "openbot-sidebar-layout-v1.json"
SIDEBAR_PINS_FILENAME = "openbot-sidebar-pins-v1.json"
SIDEBAR_PIN_LIMIT = 1000
SIDEBAR_PEOPLE_SECTION_ID = "people"
SIDEBAR_UNASSIGNED_SECTION_ID = "unassigned"
SIDEBAR_SECTIONS_LIMIT = 100
SIDEBAR_SECTION_NAME_LIMIT = 40
SIDEBAR_IDENTIFIER_LIMIT = 128
SIDEBAR_MAX_FOLDER_DEPTH = 3
UUID_V4_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
AGENT_NOTIFICATION_LEVELS_FILENAME = "openbot-agent-notification-levels-v1.json"
MCP_ACCESS_FILENAME = "openbot-mcp-access-v1.json"
MCP_ACCESS_LEVELS = frozenset({"none", "use", "manage"})
DEFAULT_MCP_ACCESS_EVERYONE = "use"
MCP_ACCESS_SERVER_LIMIT = 1000
MCP_ACCESS_AGENT_LIMIT = 1000
MCP_ACCESS_ROLE_LIMIT = 100
APPROVAL_AUTOMATION_FILES = (
    "openbot-approval-automation-v3.json",
    "openbot-approval-automation-v2.json",
    "openbot-approval-automation-v1.json",
)
AGENT_API_KEYS_DIRNAME = "agent-api-keys"
WRITTEN_KEYS_FILENAME = ".openbot-keys"
SECRET_STORAGE_KEY_FILENAME = "secret-storage.key"
LINUX_HOSTED_SERVICE_USER_PATH = "/opt/OpenBot/hosted/service-user"
LINUX_DEFAULT_SERVICE_USER = "openbot"
LINUX_SERVICE_USER_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
LINUX_HOSTED_STATE_DIRNAME = "openbot-hosted"
LINUX_CONTAINER_STATE_DIRNAME = "openbot-container"
LINUX_KEYRING_PASSWORD_FILENAME = "keyring-password"
LINUX_HOSTED_KEYRING_PATH = "/srv/openbot-hosted/keyrings/login.keyring"
LINUX_KEYRING_FILENAME = "login.keyring"

BINDING_SCHEMA_VERSION = 1
BINDING_RESOURCE_TYPES = ("agent", "channel", "mcp", "workflow")
BINDING_CACHE_DIRNAME = ".cache"
BINDING_FILENAME = "bindings.json"
RUN_MARKER_FILENAME = "openbot-run-marker-v1.json"
RUN_MARKER_STALE_SECONDS = 180
RESERVED_MCP_SERVER_NAMES = frozenset({"computer_use"})
WORKFLOW_BUILDER_AGENT_ID = "openbot-workflow-builder"
RESERVED_AGENT_IDS = frozenset({WORKFLOW_BUILDER_AGENT_ID})

AGENT_MEMORY_APPS = ("hindsight", "mem0")
AGENT_MEMORY_APP_SET = frozenset(AGENT_MEMORY_APPS)
AGENT_MEMORY_APP_URLS = {
    "hindsight": "https://api.hindsight.ai/mcp",
    "mem0": "https://mcp.mem0.ai/mcp/",
}
AGENT_MEMORY_APP_NAMES = {
    "hindsight": "Hindsight",
    "mem0": "Mem0",
}
AGENT_MEMORY_SELF_HOSTED_APPS = frozenset({"hindsight"})
AGENT_MEMORY_BANK_ID_LIMIT = 128
AGENT_MEMORY_URL_MAX_LENGTH = 2048 - 65
AGENT_MEMORY_API_KEY_MAX_LENGTH = 8192 - len("Bearer ")
AGENT_MEMORY_SOURCE_ALLOWED_KEYS = frozenset({"app", "url", "apiKey", "bankId"})
MCP_ACCOUNT_FRAGMENT_PATTERN = re.compile(r"^#account-[A-Za-z0-9-]{1,64}$")

MANAGED_SKILL_FOLDERS = (
    (".agents", "skills"),
    (".claude", "skills"),
)
SKILL_OWNERSHIP_MARKER = ".openbot-managed.json"
SKILLS_DIRNAME = "skills"
SKILLS_CACHE_DIRNAME = ".cache"
OPENBOT_METADATA_DIRNAME = ".openbot"
SKILLS_LOCK_FILENAME = "skills-lock.json"
SKILLS_DISABLED_DIRNAME = "skills-disabled"

SAFE_STORAGE_SERVICE = "OpenBot Safe Storage"
SAFE_STORAGE_ACCOUNT = "OpenBot"
SAFE_STORAGE_V10_PREFIX = b"v10"
SAFE_STORAGE_V11_PREFIX = b"v11"
SAFE_STORAGE_OBK1_PREFIX = b"obk1"
SAFE_STORAGE_OBK1_KEY_BYTES = 32
SAFE_STORAGE_OBK1_IV_BYTES = 12
SAFE_STORAGE_OBK1_TAG_BYTES = 16
SAFE_STORAGE_PBKDF2_SALT = b"saltysalt"
SAFE_STORAGE_PBKDF2_ITERATIONS = 1003
SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS = 1
SAFE_STORAGE_LINUX_BASIC_PASSWORD = "peanuts"
SAFE_STORAGE_KEY_LENGTH = 16
SAFE_STORAGE_IV = b" " * 16

MAX_API_KEY_NAMES = 64
MAX_CHANNELS = 1000
MAX_WORKFLOWS = 200
MAX_ROUTINES_TEXT_LIMIT = 8192
ONE_TIME_ROUTINE_SCHEDULE_KIND = "once"
WEBHOOK_EVENT_TYPE_MAX_LENGTH = 256
WEBHOOK_MAX_FILTERS = 128
WEBHOOK_FILTER_POINTER_MAX_LENGTH = 2048
WEBHOOK_MAX_ROUTES = 64
WEBHOOK_SECRET_PREFIX = "whsec_"
WEBHOOK_SECRET_BYTES = 32
WEBHOOK_ALLOWED_KEYS = frozenset({"eventType", "filters"})
WEBHOOK_FILTER_ALLOWED_KEYS = frozenset({"pointer", "value"})
WEBHOOK_ROUTINE_OWNER_KINDS = ("agent", "channel")

CHANNEL_RETRY_RULES = ("wait", "backup", "lead")
CHANNEL_RETRY_RULE_SET = frozenset(CHANNEL_RETRY_RULES)
DEFAULT_CHANNEL_RETRY_RULE = "wait"
CHANNEL_PARALLEL_LIMIT_MIN = 1
CHANNEL_PARALLEL_LIMIT_MAX = 8
DEFAULT_CHANNEL_PARALLEL_LIMIT = 2
CHANNEL_ASSIGNMENT_LIMIT_MIN = 1
CHANNEL_ASSIGNMENT_LIMIT_MAX = 64
DEFAULT_CHANNEL_ASSIGNMENT_LIMIT = 8

API_KEY_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
AGENT_IMPORT_KEY_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")

OWNER_KEY = "owner"

CONTEXT_COMPACTION_SIZE_MIN_TOKENS = 100_000
CONTEXT_COMPACTION_SIZE_MAX_TOKENS = 1_000_000
DEFAULT_CONTEXT_COMPACTION_SIZE = 200_000
CONTEXT_COMPACTION_SIZE_PROVIDERS = (
    "antigravity",
    "claude",
    "codex",
    "deepseek",
    "inception",
    "opencode",
    "openrouter",
    "pi",
)
CONTEXT_COMPACTION_SIZE_PROVIDER_SET = frozenset(CONTEXT_COMPACTION_SIZE_PROVIDERS)

AGENT_SKILL_LIMITS = (32, 64, 128, 256)
AGENT_SKILL_LIMIT_SET = frozenset(AGENT_SKILL_LIMITS)
DEFAULT_AGENT_SKILL_LIMIT = 128

SERVER_PREFERENCE_FILES = {
    "timezone": "openbot-server-timezone-v1.json",
    "personality": "openbot-server-personality-v1.json",
    "busyMessageMode": "openbot-busy-message-mode-v1.json",
    "agentDefaults": "openbot-agent-defaults-v1.json",
    "memoryLimit": "openbot-agent-memory-limit-v1.json",
    "skillLimit": "openbot-agent-skill-limit-v1.json",
    "memoryReview": "openbot-memory-review-v1.json",
    "skillLearning": "openbot-skill-learning-v1.json",
    "promptCacheTtl": "openbot-prompt-cache-ttl-v1.json",
    "browsingMemory": "openbot-browsing-memory-v1.json",
    "claudeUserSetup": "openbot-claude-user-setup-v1.json",
    "cacheExpiryCompaction": "openbot-cache-expiry-compaction-v1.json",
    "mediaApprovalCredits": "openbot-media-approval-credits-v1.json",
    "claudeCompactWindow": "openbot-claude-compact-window-v1.json",
    "contextCompactionSizes": "openbot-context-compaction-sizes-v1.json",
    "machineAlerts": "openbot-machine-alerts-v1.json",
    "modelVisibility": "openbot-model-visibility-v1.json",
    "turnLimits": "openbot-host-turn-limits-v1.json",
    "ownerNotificationLevel": "openbot-agent-notification-levels-v1.json",
}

DEFAULT_APPROVAL_AUTOMATION = {
    "defaultAutoApprove": True,
    "autoApproveOverrides": {},
}

DEFAULT_SERVER_PREFERENCES = {
    "timezone": None,
    "personality": {"responseStyle": "natural"},
    "busyMessageMode": {"mode": "steer"},
    "agentDefaults": {
        "allowAutomation": False,
        "allowNewChat": True,
        "quickAcknowledgement": False,
        "planStartAfterMs": 10000,
        "automationRunsPerHour": 30,
        "commitCoAuthor": True,
    },
    "memoryLimit": {"limit": 256},
    "skillLimit": {"limit": DEFAULT_AGENT_SKILL_LIMIT},
    "memoryReview": {"interval": 20},
    "skillLearning": {"mode": "automatic"},
    "promptCacheTtl": "5m",
    "browsingMemory": {"enabled": False},
    "claudeUserSetup": False,
    "cacheExpiryCompaction": True,
    "mediaApprovalCredits": {
        "agents": True,
        "askWhenBlocked": True,
        "credits": 50,
        "imageModel": None,
        "videoModel": None,
    },
    "contextCompactionSizes": [],
    "machineAlerts": {
        "diskPercent": 90,
        "memoryPercent": 90,
        "cpuPercent": 95,
        "responsibleMemberId": None,
    },
    "modelVisibility": [],
    "turnLimits": {
        "turnLimit": None,
        "agentTaskLimit": None,
    },
    "ownerNotificationLevel": None,
}
