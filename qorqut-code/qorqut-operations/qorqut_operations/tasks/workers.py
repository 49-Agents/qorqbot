"""Safe, shared Task Worker identity projection.

A worker may be a session the host runs (its ``sessions`` table, when the assembly has one). One that has ended or
crashed stays a recorded worker, since it can be reopened, and is shown as ``ended``."""

import json


class People:
    """Principals, agent profiles and the owner, each read once however many Tasks name them."""

    def __init__(self, uow):
        self.uow, self.principals, self.profiles = uow, {}, {}
        self.sessions, self.hosts_sessions = {}, None
        installation = uow.repository("installation").get("service")
        self.owner = installation["owner_principal_id"] if installation else None

    def principal(self, identity):
        if identity not in self.principals:
            self.principals[identity] = self.uow.repository("principals").get(identity)
        return self.principals[identity]

    def profile(self, identity):
        if identity not in self.profiles:
            self.profiles[identity] = self.uow.repository("agent_profiles", project_id=None).get(identity)
        return self.profiles[identity]

    def session(self, identity):
        """``(state, end_reason)`` of the session this agent is, or None when it is none."""
        if self.hosts_sessions is None:
            self.hosts_sessions = bool(self.uow.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone())
        if identity not in self.sessions:
            self.sessions[identity] = self.uow.connection.execute(
                "SELECT state,end_reason FROM sessions WHERE id=?", (identity,)).fetchone() if self.hosts_sessions else None
        return self.sessions[identity]

    def ended(self, identity) -> bool:
        found = self.session(identity)
        return bool(found) and found["state"] in ("ended", "crashed")

    def marked(self, identity, name) -> str:
        """``name``, saying that it has ended, where workers are listed by name alone."""
        return f"{name} (ended)" if self.ended(identity) else name

    def live(self, identity) -> bool:
        """Whether this worker can still act: an active principal that is not a session which is over or has reported."""
        principal = self.principal(identity)
        if not principal or not principal["active"]:
            return False
        found = self.session(identity)
        return found is None or not (self.ended(identity) or found["end_reason"] == "done")


def project_workers(uow, task, people=None):
    people = people or People(uow)
    ids = list(task.get("worker_ids_json") or [])
    workers = []
    for identity in ids:
        principal = people.principal(identity)
        if not principal or principal["kind"] not in {"human", "agent"}:
            continue
        profile = people.profile(identity) if principal["kind"] == "agent" else None
        workers.append({"id": identity, "kind": principal["kind"], "display_name": principal["display_name"],
                        "is_owner": identity == people.owner, **({"name": profile["name"]} if profile else {}),
                        **({"ended": True} if principal["kind"] == "agent" and people.ended(identity) else {})})
    return {"worker_ids": ids, "workers": workers, "user_needed": people.owner is not None and people.owner in ids,
            "latest_completed_at": task.get("latest_completed_at")}


def left_behind(uow, session_id) -> list[dict]:
    """The "working" Tasks nobody is on once this session is over: it is one of their workers and no other can act.

    Read only; nothing about them changes. ``session_id`` itself counts as over whatever its state still says."""
    people, found = People(uow), []
    for row in uow.connection.execute(
            "SELECT t.id,t.project_id,t.title,t.worker_ids_json,t.fields_json FROM tasks t WHERE t.status='working' AND t.archived=0 "
            "AND EXISTS(SELECT 1 FROM json_each(t.worker_ids_json) w WHERE w.value=?) ORDER BY t.updated_at DESC, t.id",
            (session_id,)).fetchall():
        if any(people.live(other) for other in json.loads(row["worker_ids_json"]) if other != session_id):
            continue
        typed = json.loads(row["fields_json"] or "{}").get("$task") or {}
        found.append({"id": row["id"], "project_id": row["project_id"], "title": row["title"],
                      "next_step": typed.get("next_step") or ""})
    return found
