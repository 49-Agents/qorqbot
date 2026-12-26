from qorqut.extensions import Extension, ServiceDeclaration
from qorqut_operations.contracts import DomainError

ID = "mail"
ENGINE, ARRIVALS = "mail_engine", "mail_arrivals"


def _running(service):
    return service.running()


class Mail(Extension):
    id = ID

    def __init__(self):
        self.runtime = self._engine = self._arrivals = None

    def sources(self):
        from qorqut.mail_engine.arrivals import source_handler
        return (source_handler(),)

    def install(self, runtime):
        self.runtime = runtime

    def services(self):
        runtime = self.runtime
        if runtime is None:
            return ()
        if self._engine is None:
            from qorqut.mail_engine.supervisor import MailEngine
            self._engine = MailEngine(runtime.paths, runtime.selection)
        if self._arrivals is None:
            from qorqut.mail_engine.arrivals import Arrivals
            from qorqut.mail_engine.client import Engine
            self._arrivals = Arrivals(runtime, engine=Engine(runtime.paths))
        return (ServiceDeclaration(ENGINE, self._engine, start_before="sandbox", stop_before="activity",
                                   running=_running, timeout=15),
                ServiceDeclaration(ARRIVALS, self._arrivals, start_before="sandbox", stop_before=ENGINE, running=_running))


def create(config=None):
    if config:
        raise DomainError("invalid_installation", "The email engine extension takes no configuration")
    return Mail()
