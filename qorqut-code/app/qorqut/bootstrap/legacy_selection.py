"""Read a selection as it will be after the legacy carry-overs of the extensions that came under the extension contract."""

TREG_FACTORY = 'qorqut_treg.extension:create'
# The old entries of the extensions that are built-in folders now; their carry-overs take these entries out of the selection
# (the retired Google Calendar entry is taken out with Google's).
LEGACY_FACTORIES = frozenset({
    TREG_FACTORY,
    'qorqut_openrouter.extension:create',
    'qorqut_slack.extension:create',
    'qorqut_whatsapp.extension:create',
    'qorqut_telegram.extension:create',
    'qorqut_google.extension:create',
    'qorqut_google_calendar.extension:create',
    'qorqut_fastmail.extension:create',
})


def effective_entries(entries):
    """Omit the old entries of the converted extensions and leave all other validation to the selection reader."""
    if not isinstance(entries, (list, tuple)):
        return entries
    return [entry for entry in entries
            if not (isinstance(entry, dict) and isinstance(entry.get('factory'), str) and entry['factory'] in LEGACY_FACTORIES)]


def effective_selection(path):
    """The extension selection of an installation, from its ``config/extensions.json`` at ``path``."""
    from qorqut.extensions import installed_selection
    from qorqut.installation import extensions_configuration
    return installed_selection({"extensions": effective_entries(extensions_configuration(path)["extensions"])})
