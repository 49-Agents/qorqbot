# Synthetic workflow example

These are demonstration instructions, tools and argument values, not installed
owner preferences. The workflow prepares an outline; it never publishes or
contacts a provider. `normalize-results` separately demonstrates JSON input and
output schemas, a Python helper module, and a JSON data resource.

The example assumes an initialized disposable `layer`, an explicitly registered
`python` runtime, and this package imported through `layer.authoring.import_package`.
Use explicit disposable root/state paths; do not point the example at live data.

```python
actor = {"actor_id": "example-owner", "actor_kind": "owner"}
wf = layer.workflows
run = wf.start(
    "example-project-workflow/landing-page", actor,
    operation_id="example-start",
)["run"]
run_id = run["run_id"]
# run.state is waiting_arguments; tone already has the unconfirmed default plain.
wf.supply_arguments(run_id, {
    "product_name": {"value": "Example", "source": "synthetic-owner"},
    "audience": {"value": "Designers", "source": "synthetic-owner", "confirmed": True},
}, actor, "example-inputs")
wf.start_step(run_id, "brief", actor, "example-brief-start")
wf.complete_step(run_id, "brief", actor, "example-brief", "Prepared the brief")
wf.supply_arguments(run_id, {
    "primary_keyword": {
        "value": "example", "source": "synthetic-brief",
        "note": "Derived from the accepted product name in the brief",
    },
}, actor, "example-derived")
# Both draft-copy and collect-assets are ready and can proceed independently.
wf.complete_step(run_id, "draft-copy", actor, "example-copy", output={"headline": "Example"})
wf.complete_step(run_id, "collect-assets", actor, "example-assets", output={"images": []})
wf.supply_arguments(run_id, {
    "launch_date": {"value": "2026-10-26", "source": "synthetic-owner"},
}, actor, "example-date")
result = wf.complete_step(run_id, "assemble", actor, "example-assemble", "Prepared outline", {
    "title": "Example for designers", "sections": ["hero", "proof", "cta"],
})
assert result["run"]["state"] == "completed"
assert result["run"]["steps"][-1]["verification"] == "verified"
```

The first three completions are declared. Only `assemble` has a verifier. Omitting
`cta` produces a failed attempt with feedback and leaves that step incomplete;
submit corrected output using a new completion operation ID. Reusing an ID with
changed output is a conflict. Missing runtime or changed verifier code persists a blocked attempt and raises
`verification_blocked` with the run view in its details. Existing runs keep their frozen instructions when the package is
edited, but require the pinned verifier revision.

## The release-note workflow

`release-note` is a short workflow that shows the step fields and the run block;
it contacts nothing and publishes nothing. `run` asks for a fresh session and
adds a line of text to the run's first message; `output` names the schema the
result must match. The `write` step is finished by a reviewer (`check: {kind:
review}`), is announced when done (`notify`), is handed the frozen `brief` text
and the output of `gather` when it becomes ready (`context`), and carries a hook
text for when it is sent back (`hooks`).

```python
wf.complete_step(run_id, "gather", actor, "gathered", "listed", {"changes": ["a"]})
ready = wf.get(run_id)["run"]["ready_steps"][0]
# ready["context"]: the brief text, then gather's note and output
wf.submit_step(run_id, "write", actor, "written", "done", {"title": "T", "body": "B"})
wf.review_step(run_id, "write", reviewer, "reviewed", True)
wf.set_output(run_id, actor, "result", {"title": "T", "body": "B"}, "Done")
```

The engine records all of this and runs none of it: the host reads `run.session`,
looks up the `check`, tells whom `notify` names and performs the hook.

For the complete API and trust boundary, see [workflows](../../../docs/WORKFLOWS.md)
and [tools](../../../docs/TOOLS.md).
