# The factories that a carry-over removes from the selection.
LEGACY_FACTORIES = frozenset({
    'qorqut_treg.extension:create', 'qorqut_openrouter.extension:create', 'qorqut_slack.extension:create',
    'qorqut_whatsapp.extension:create', 'qorqut_telegram.extension:create', 'qorqut_google.extension:create',
    'qorqut_google_calendar.extension:create', 'qorqut_fastmail.extension:create'})


def effective_entries(entries):
    """``entries`` without the old ones; anything else is left for the selection reader to judge."""
    if not isinstance(entries, (list, tuple)):
        return entries
    return [entry for entry in entries
            if not (isinstance(entry, dict) and isinstance(entry.get('factory'), str)
                    and entry['factory'] in LEGACY_FACTORIES)]


def effective_selection(path):
    from qorqut.extensions import installed_selection
    from qorqut.installation import extensions_configuration
    return installed_selection({"extensions": effective_entries(extensions_configuration(path)["extensions"])})
