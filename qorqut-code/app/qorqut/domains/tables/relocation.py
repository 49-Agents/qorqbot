from __future__ import annotations

from qorqut_operations.tasks.relocation import AdapterReport, existing_tables, marks

from qorqut.domains.tasks.relocation import (ACTIVE_WORK, KEY_TAKEN, LINK_TAKEN, active_rows, carry, carry_card,
                                             conversations_of, decoded, input_links_of, link_places, message_count, snapshot,
                                             source_key, taken, work_report)


def strings(value):
    """Every string in a JSON value, but not the keys."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from strings(item)


class TableHostRelocation:
    """The host's ``RelocationAdapter`` of a Table move."""

    name = "host"

    def _rows(self, uow, move):
        connection, tables = uow.connection, existing_tables(uow)
        found = [read(connection, tables, move) for read in (self.conversations, self.cards, self.input_links)]
        return found, {"private_messages": message_count(connection, found[0]), "focus_cards": len(found[1]), "input_links": len(found[2])}

    def inspect(self, uow, move) -> AdapterReport:
        connection = uow.connection
        (conversations, cards, links), counts = self._rows(uow, move)
        material = snapshot(conversations, cards, links)
        blockers = [
            *taken(connection, KEY_TAKEN.format("owner_conversations"),
                   [((source_key("table", move.destination, row["source_id"]),),) for row in conversations],
                   "conversation_exists", "The destination project already has a private conversation for this table"),
            *taken(connection, KEY_TAKEN.format("focus_cards"), [((self.rekeyed(row, move),),) for row in cards],
                   "focus_card_exists", "The destination project already has a Focus card for this table"),
            *taken(connection, LINK_TAKEN, [place[:1] for place in link_places("table", links, move)],
                   "input_link_exists", "The destination already has this input dependency"),
            *self.active_work(connection, existing_tables(uow), move, material)]
        return AdapterReport(counts, blockers, material)

    @staticmethod
    def conversations(connection, tables, move):
        return conversations_of("table", connection, tables, move)

    @staticmethod
    def cards(connection, tables, move):
        if "focus_cards" not in tables:
            return []
        keys = [source_key("table", move.source, identity) for identity in move.ids]
        return connection.execute(f"SELECT * FROM focus_cards WHERE source_key IN {marks(keys)} ORDER BY id", keys).fetchall()

    @staticmethod
    def rekeyed(row, move):
        return source_key("table", move.destination, row["source_key"].rpartition(":")[2])

    @staticmethod
    def input_links(connection, tables, move):
        return input_links_of("table", connection, tables, move)

    @staticmethod
    def active_work(connection, tables, move, material):
        """Active work whose stored request holds the id of a moved table anywhere: a table id is a UUID, so any match is it."""
        ids, found = set(move.ids), []
        for table in ACTIVE_WORK:
            columns = ("change_set", "expected_targets_json") if table == "signoffs" else ("arguments_json",)
            rows = active_rows(connection, tables, table, columns, "tables")
            if rows is not None:
                hits = [row.pop("id") for row in rows
                        if not ids.isdisjoint(strings([decoded(value) for name, value in row.items() if name != "id"]))]
                found += work_report(table, hits, "tables", material)
        return found

    def apply(self, uow, move, at):
        (conversations, cards, links), counts = self._rows(uow, move)
        carry(uow, "table", move, conversations, links, at)
        for row in cards:
            carry_card(uow, row, at, source_key=self.rekeyed(row, move))
        return counts
