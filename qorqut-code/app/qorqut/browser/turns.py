from qorqut_operations.contracts import utc_now


class BrowserTurnQueue:
    """Only releases what older versions left behind: browsers are lease-free now."""

    def recover(self, uow):
        uow.require_write()
        stamp = utc_now()
        return uow.connection.execute(
            "UPDATE browser_turns SET state='released',lease_id=NULL,lease_until=NULL,command_id=NULL,command_until=NULL,"
            "reason='browser turns are not used any more',released_at=?,updated_at=?,revision=revision+1 "
            "WHERE state IN ('queued','owning')", (stamp, stamp)).rowcount
