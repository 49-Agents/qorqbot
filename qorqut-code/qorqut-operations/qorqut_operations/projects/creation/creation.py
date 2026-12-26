"""Makes one project: its row, and its folder with nothing but the empty folders of ``LAYOUT``. A folder that exists is never taken over."""

import os
import re
import unicodedata

from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import (ExpectedTarget, FieldChange, PreparedChange, PreviewResource, ResourceRef,
                                         StructuredPreview, new_id, plain)
from qorqut_operations.errors import DomainError, require
from qorqut_operations.projects import hierarchy
from qorqut_operations.storage.directories import RegisteredDirectoryTarget, observe_directory
from qorqut_operations.storage.directory_layout import ACTION as DIRECTORY_ACTION, checked_values, directory_values

ACTION = "create_project"
DIRECTORIES = "project_creation_directories"
NAMES = "project_creation_names"
LAYOUT = ("code", "work")
SLUG = re.compile(r"[a-z][a-z0-9-]{0,63}")
SUGGESTIONS = 1000


def derive_slug(name):
    words = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", words).strip("-")
    return (slug if slug[:1].isalpha() else f"project-{slug}")[:64].rstrip("-")


def numbered(slug, number):
    suffix = f"-{number}"
    return slug[:64 - len(suffix)].rstrip("-") + suffix


def _new(resource_type, name):
    return ResourceRef(resource_type, name, None, "global")


class Creation:
    """``operations`` has the functions of the host, which are asked anew each time."""

    def __init__(self, operations):
        self.operations = operations

    def register_targets(self):
        self.operations.application.register_target_resolver(NAMES, self.name_snapshot)
        self.operations.application.register_target_resolver(DIRECTORIES, self.directory_snapshot)

    @staticmethod
    def name_snapshot(ctx, resource, uow):
        return uow.connection.execute("SELECT id,revision FROM projects WHERE lower(slug)=?", (resource.resource_id.lower(),)).fetchone()

    @staticmethod
    def location(folder):
        """The ``slug`` and ``folder``, as ``placed`` gives them, of a path below the projects directory; None if it is no project's."""
        parts = folder.split("/") if isinstance(folder, str) else [""]
        names, between = parts[::2], parts[1::2]
        if (len(names) == len(between) or not SLUG.fullmatch(parts[-1]) or {*between} - {hierarchy.SUBPROJECTS}
                or any(name in ("", ".", "..") or "\\" in name or "\0" in name for name in names)):
            return None
        return {"slug": parts[-1], "folder": folder if between else None}

    @staticmethod
    def placed(parent, slug):
        return {"slug": slug, "folder": hierarchy.stored_folder(parent, slug)}

    def directory_target(self, resource) -> RegisteredDirectoryTarget:
        location = self.location(resource.resource_id)
        require(location is not None and resource == _new(DIRECTORIES, resource.resource_id), "Invalid project folder", "invalid_plan")
        host = self.operations
        return RegisteredDirectoryTarget(host.operations_root, host.relative_path(host.project_root(location)), host.staging_root)

    def directory_snapshot(self, ctx, resource, uow):
        found = observe_directory(self.directory_target(resource))
        return {"content_hash": found} if found else None

    def variants(self, slug) -> list[str]:
        """What the projects directory has under this name but for the case of its letters, which some file systems ignore."""
        folder = self.operations.project_root({"slug": slug})
        try:
            return sorted(name for name in os.listdir(folder.parent) if name != slug and name.lower() == slug)
        except FileNotFoundError:
            return []

    def occupied(self, slug, uow, location=None) -> bool:
        """Slugs are unique in the whole store, also below a parent."""
        root = self.operations.project_root
        return (self.name_snapshot(None, _new(NAMES, slug), uow) is not None
                or bool(location and location.get("folder")) and os.path.lexists(root(location))
                or os.path.lexists(root({"slug": slug})) or bool(self.variants(slug)))

    def taken(self, slug, uow, parent=None) -> DomainError:
        numbers = (numbered(slug, number) for number in range(2, SUGGESTIONS))
        free = next((name for name in numbers if not self.occupied(name, uow, self.placed(parent, name))), None)
        return DomainError("revision_conflict", "That project folder name is taken; choose another one",
                           details={"slug": slug, **({"suggested_slug": free} if free else {})})

    def require_free(self, slug, uow, parent=None):
        if self.occupied(slug, uow, self.placed(parent, slug)):
            raise self.taken(slug, uow, parent)

    def require_no_variant(self, slug, uow):
        """After the preparation. Whether a folder of exactly this name is the plan's own is for the file effect to tell."""
        if self.variants(slug):
            raise self.taken(slug, uow)

    @staticmethod
    def _owner(uow):
        installation = uow.repository("installation").get("service", required=True)
        owner = uow.repository("principals").get(installation["owner_principal_id"])
        return installation, owner, owner is not None and owner["kind"] == "human" and bool(owner["active"])

    def prepare(self, builder, args, uow):
        name, summary = args["name"].strip(), args.get("summary", "").strip()
        require(0 < len(name) <= 200, "A project needs a name of up to 200 characters",
                field_errors={"name": "Enter a name of up to 200 characters"})
        require(len(summary) <= 2000, "The description is limited to 2000 characters",
                field_errors={"summary": "Use up to 2000 characters"})
        installation, owner, active = self._owner(uow)
        require(active, "Project creation requires an active installation owner", "forbidden")
        builder.expect(ref("installation", "service", None, "global"), installation)
        builder.expect(ref("principals", owner["id"], None, "global"), owner)
        parent, below, inside = None, {}, " "
        if args.get("parent_project_id"):
            parent = hierarchy.require_parent(uow.connection, args["parent_project_id"])
            builder.expect(ref("projects", parent["id"], None, "global"), uow.repository("projects").get(parent["id"]))
            inside = f", a subproject of {parent['name']}, "
        slug = args.get("slug") or derive_slug(name)
        self.require_free(slug, uow, parent)
        location, project_id = self.placed(parent, slug), new_id()
        if parent is not None:
            below = {"parent_id": parent["id"], "folder": location["folder"]}
        relative = location["folder"] or slug
        folder_ref, shown = _new(DIRECTORIES, relative), f"{self.operations.projects_directory}/{relative}"
        for resource in (_new(NAMES, slug), folder_ref):
            builder.targets[resource] = ExpectedTarget(resource, exists=False)
        project = {"id": project_id, "slug": slug, "workspace": str(self.operations.project_root(location)), "name": name,
                   "config_json": {"one_liner": summary, "code": []}, **below}
        builder.record("projects", project_id, None, {"project": project, "owner_id": owner["id"], "directories": [*LAYOUT]}, action=ACTION,
                       project_id=None, namespace="global", label=name)
        builder.changes.append(PreparedChange("file", folder_ref, DIRECTORY_ACTION, directory_values(LAYOUT)))
        resource = PreviewResource(DIRECTORIES, relative, shown)
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(
            resource, (FieldChange("folders", None, [shown, *(f"{shown}/{part}" for part in LAYOUT)]),)))
        builder.effects.append(
            f"Creates only this new project{inside}and the folder {shown} with an empty code folder and an empty work folder in it. "
            "It creates no agents, documents, Tasks, routines, Context inputs, external accounts, domains, repositories or sessions. "
            "Every active global agent reaches the new project at once.")
        return builder.build()

    def check_frozen(self, plan, uow):
        """The values of the one record change of a plan that is still what ``prepare`` makes."""
        created = [change for change in plan.changes if change.action == ACTION]
        folders = [change for change in plan.changes if change.kind == "file"]
        require(len(created) == len(folders) == 1 and len(plan.changes) == 2 and folders[0].action == DIRECTORY_ACTION
                and folders[0].resource.resource_type == DIRECTORIES, "The plan does not create exactly one project", "invalid_plan")
        values, differs = plain(created[0].values), ("The project differs from what preparation writes", "invalid_plan")
        require(values.keys() == {"project", "owner_id", "directories"}, *differs)
        project = values["project"]
        require(isinstance(project, dict) and SLUG.fullmatch(str(project.get("slug"))) is not None
                and {*(project.get("config_json") or ())} == {"one_liner", "code"} and values["directories"] == [*LAYOUT], *differs)
        slug, parent_id, parent = project["slug"], project.get("parent_id"), None
        require(not project.keys() - {"id", "slug", "workspace", "name", "config_json", "parent_id", "folder"}
                and (parent_id is None) == (project.get("folder") is None), *differs)
        if parent_id is not None:
            parent = hierarchy.require_parent(uow.connection, parent_id)
        location = self.placed(parent, slug)
        require(project.get("folder") == location["folder"], "The parent project moved after preparation", "revision_conflict")
        require(created[0].resource == ref("projects", project["id"], None, "global")
                and folders[0].resource == _new(DIRECTORIES, location["folder"] or slug)
                and checked_values(folders[0].values) == LAYOUT, "The project folder differs from the project", "invalid_plan")
        require(project["workspace"] == str(self.operations.project_root(location)), "The project location changed after preparation",
                "revision_conflict")
        _, owner, active = self._owner(uow)
        require(active and owner["id"] == values["owner_id"], "The installation owner changed after preparation", "revision_conflict")
        self.require_no_variant(slug, uow)
        return values

    def validate(self, ctx, plan, uow):
        self.check_frozen(plan, uow)

    def apply(self, ctx, plan, uow):
        project = self.check_frozen(plan, uow)["project"]
        uow.repository("projects").insert(project)
        identity, slug = project["id"], project["slug"]
        return {"project": {"id": identity, "slug": slug, "name": project["name"], "summary": project["config_json"]["one_liner"],
                            "workspace_path": project["workspace"], "parent_id": project.get("parent_id")},
                "project_id": identity, "slug": slug}
