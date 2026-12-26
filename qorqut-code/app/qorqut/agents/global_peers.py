def global_peer(uow, identity):
    from qorqut.management.identity import configured_ordubashy
    return configured_ordubashy(uow) == identity
