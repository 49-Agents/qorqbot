# Interrupted document application recovery

## Cause and fix

A file application can replace its file successfully and then fail on a transient
storage error before its record transaction finishes. The receipt becomes failed,
while its resource claims intentionally remain: releasing them would expose file
bytes that disagree with the document record.

Every start takes up each failed change that still holds its resource claims, once, whatever its saved error
says. The claims are the sign of a half-done change: a change of which nothing was written releases them at once.
Each attempt uses the existing exact application executor; it revalidates current authority, targets and file
hashes, finalizes records and releases claims only on success. A change that the owner approved (a Signoff) goes back
to the Signoff worker with the same approved content, unless it was replaced or decided again since. While Qorqbot
runs, only failures that are marked as retryable are tried again. An error that stays is therefore met once per start.
It never stops the start.

## A change that can never be finished

The start gives a half-done change up in two situations:

- One of its files now holds other content than the old and the new one.
- The attempt is refused for a lasting reason. The fixed list is `LASTING` in `storage/executor.py`: for example, the
  rights, the profile or the record changed since.

Giving up does not touch a file. It releases the claims, so the document can be read and edited again, and the receipt
keeps the prepared content and says `"outcome": "not done"`. One log line names the change and the reason. Every other
error keeps the claims, and the next start tries again.

Limits:

- If one change has several files, those that are already written stay as they are.
- A file of an existing document then differs from its record, as after any edit outside Qorqbot. The next backup
  refuses and its card names the document, until the owner saves it once. A registered file that is missing cannot be
  opened and saved; that backup is refused without naming it.
- An approved change (a Signoff) that also starts something, for example a message, a call or a queued job, is never
  taken up or given up by a start. The one exception is an upload to the Context with its one `context.file` job: the
  start finishes it, and the background model then files the uploaded text, as the approval intended. If any other
  such change is half done, it keeps its claims, and every backup is refused until somebody
  repairs it by hand. The card then says only that an earlier change is half finished.
- The same is true for a change whose saved plan cannot be read.

## Manual repair of one stuck receipt

Startup recovery does not replay a receipt whose bound profile or policy revision changed:
automatic replay must not override an authority change. It gives such a receipt up, as described above. An
operator who wants the earlier file back instead can do this before the start, and only after rechecking the
receipt, claims, document record and file facts:

1. Back up the exact receipt, claims, document record, current file and both saved
   byte versions privately. Retain both versions even after recovery succeeds.
2. Use installation maintenance/writer admission and the receipt's application
   and file locks. Recheck the recorded revision, current after hash and absence
   of a newer revision. Stop on any difference.
3. Restore the proven before bytes with an expected-current-hash check. Use the
   existing `release_unchanged` bookkeeping to release the old receipt's claims
   and restore document availability. Do not mark its old mutation applied, edit
   its authority binding or discard the receipt.
4. After leaving maintenance, submit the saved intended update afresh through the
   canonical application, using the original agent's current authority, current
   document revision and a new idempotency key. If current policy rejects it, leave
   the committed document readable and retain the intended update for owner review;
   never weaken policy to force it through.
5. Verify reads. Do not wake the agent or
   alter paused tasks/inbox state as a side effect.
