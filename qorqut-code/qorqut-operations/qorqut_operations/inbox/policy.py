from .catalog import MUTATION_ENTRIES, READ_ENTRIES

# Every agent may use these without a grant of its role.
INBOX_OPERATIONS = frozenset(entry.name for entry in (*MUTATION_ENTRIES, *READ_ENTRIES))
