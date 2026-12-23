"""Constants for the Streamline SOUND integration."""

from datetime import timedelta

from .api import QUALITY_HIGH

DOMAIN = "streamline_sound"

MANUFACTURER = "Streamline"
MODEL = "SOUND"

# What the configured key may do, worked out when the entry is set up.
CONF_KEY_SCOPE = "key_scope"
SCOPE_NONE = "none"
SCOPE_LIMITED = "limited"
SCOPE_OWNER = "owner"

CONF_QUALITY = "quality"
DEFAULT_QUALITY = QUALITY_HIGH

# The media players the SOUND player offers as speakers. Empty means all.
CONF_SPEAKERS = "speakers"

# The dashboard card: one JavaScript module inside the integration's folder,
# served by Home Assistant under this address.
CARD_URL_BASE = f"/{DOMAIN}"
CARD_FILE = "streamline-sound-card.js"

# One round of reads a minute. Every route in it answers from memory.
UPDATE_INTERVAL = timedelta(seconds=60)

# The library counts come from SOUND's library cache. They are read again
# when the scan counter moves, and at most this often otherwise.
STATS_MAX_AGE = timedelta(hours=6)
# After a failed read of the counts, wait this long before the next try, so
# a server that is still starting is not asked every minute.
STATS_RETRY_AFTER = timedelta(minutes=10)

# A start time is worked out from the uptime on every poll. Differences
# smaller than this are clock noise, not a restart.
STARTED_TOLERANCE = timedelta(seconds=30)

# SOUND's own word, in `degraded`, for "the counts are not ready yet".
STATS_WARMING = "stats:warming"
