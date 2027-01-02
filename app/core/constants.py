"""Constants shared across ingestion and migration."""

# Device context keys that get promoted from metadata to dedicated columns.
# These are stripped from the properties JSONB on ingest.
DEVICE_CONTEXT_KEYS = frozenset(
    {
        "device_id",
        "device_model",
        "device_type",
        "system_version",
        "app_version",
        "build_number",
        "screen_resolution",
        "locale",
        "timezone",
        "is_testflight",
    }
)

# Mapping from metadata key names to Event model column names
# (where the names differ between SDK payload and DB column)
METADATA_TO_COLUMN = {
    "system_version": "os_version",
}

# On a website's event whose browser kept no visitor id: the id lasts one page, so it counts no one.
VISITOR_NOT_KEPT = "visitor_not_kept"

# A website's script error. The page did it, not the visitor: a tab left open can send one days later.
SCRIPT_FAILED = "script_failed"
# A page was up on a screen with nobody at it: no visitor and no visit (docs/adrs/008).
SCREEN_SHOWN = "screen_shown"
