from qorqut.agents.global_scope import active_global


class HostLookup:
    """The ``LookupHost`` of the engine's record items: the host adds only who is a current agent."""

    def material_resource(self, ctx, identity, uow):
        return None

    def current_agent(self, uow, row):
        return active_global(uow.connection, row["agent_id"]) is not None

    def fallback_subtype(self, table, row):
        return None

    def relationship_item(self, ctx, item, table, row, uow):
        return item

    def fingerprint_content(self, ctx, table, row, content, uow):
        return False

    def include_candidate(self, ctx, table):
        return True
