# Copying a completed Agentic installation

The receipt described here matters only after the first finished managed update.
An installation that never had one holds no record of its directories, so a plain
copy of it at the original path opens without a receipt, and nothing in the
product refuses a second copy.

An ordinary managed update still requires the original directory identities.
An installer copying a completed installation can call
`copy_identity.authorize_copy(source_paths, destination_root)` after copying its
binding, authored tree, Git history and a consistent runtime database snapshot.
The source is verified through read-only SQLite transactions and can stay online.
An unfinished source update is refused. The destination binding must match the
verified source exactly, and an existing copy receipt is never overwritten.

The destination must retain its canonical instance paths, for example inside an
isolated mount namespace. Arbitrary path relocation is not supported here.
The private receipt binds exact completed intent hashes, the module identity and
source directory identities to the destination directories. Directories are
compared as a start compares them: file number and mode must match, and each
directory must be on the volume of its parent. Saved device numbers are not
compared, because a restart can change them. It authorizes only
that directory substitution; opening the destination still verifies its complete
retained contents, Git proof, runtime events and ancestry. A second copy of an
updated installation needs its own receipt. Pending-update and publication identity checks are unchanged.

## A restore, when the original folders are gone

`copy_identity.authorize_restored(paths)` is for a restore only. No start calls
it. The restore calls it once, holding the lifetime lock, after the Agentic
folder, its state and the binding are in place at the original path. It takes the
source directory identities from the retained updates and writes the receipt for
the directories that are there now. If the installation opens without one (no
managed update, or the updates name these directories), it writes none. It
refuses an unfinished update, a journal that differs from its intent, a binding
of another path or instance, and a receipt it would not have written itself. It
removes the receipt that it wrote if the installation does not open with it.
Calling it again after a stop is safe.

A restore of a restored installation can leave updates that name different
source directories. Only then the receipt has version 2, with a source for each
update. Earlier releases refuse version 2.

The product cannot tell whether the original directories still exist elsewhere.
If they do, both installations start. A receipt of an earlier restore has to be
moved away first.

Pre-consolidation history is reconstructed from its original verified source
bytes. New inventories continue to use the Agentic instruction library.
