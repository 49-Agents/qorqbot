RESOURCE_TYPE = "documents"


def _becomes(availability):
    def change(self, uow, resource):
        uow.connection.execute("UPDATE documents SET availability=? WHERE id=?", (availability, resource.resource_id))
    return change


class DocumentLifecycle:
    """What a file receipt does to the availability of its documents."""

    applying = _becomes("applying")
    conflicted = _becomes("conflicted")
    released = _becomes("ready")

    def applied(self, uow, resource):
        uow.completed_file_documents.add((resource.project_id, resource.resource_id))
        self.released(uow, resource)
