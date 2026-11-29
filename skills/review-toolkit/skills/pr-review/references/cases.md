# Cases

Maintenance: at most five cases; a new incident replaces a case. It becomes a rule in `SKILL.md` as well only when a case alone cannot make the reviewer take the step that would have caught it, and the commit says why. An addition to `SKILL.md` or to these cases names a deletion of at least the same size in the same commit, or states the growth and the reason for it.

## 1. Dependency knowledge in a core component

- **In the PR.** A generic ownership walker learned one provider's kinds and labels, so that virtual machines created without an ownerReference resolved to their application.
- **Why it was accepted.** The missing ownerReference was upstream behaviour and the bridge was small; the reviewer asked for tests on its guard, which made the provider branch permanent.
- **What it was.** Provider knowledge in a package meant to know none. The alternative, a label from the chart that creates the machines, changes the node template: every worker pool rolls and existing machines need a migration. On cost, the original choice was defensible.
- **How it ended.** A later rework moved ownership to the chart label and paid that price.

## 2. A test over other components' files

- **In the PR.** A new API field with declarations for several applications, and a unit test that globbed other components' charts, matched templates by regexp and compared about seventy hand-typed values.
- **Why it was accepted.** The author's claims were true, the test was green, and an accepted design, approved by the same reviewer, prescribed it.
- **What it was.** A copy of other charts' defaults with no consumer yet, guarded by a test that detects change, not defects, and couples one package to the sources of others.
- **How it ended.** It was approved and merged; the maintainer later judged it the wrong thing fixed by the wrong mechanism.

## 3. The backup series

- **In the PR.** Each change in a backup driver added a wait, a refusal or an uncached read: hold the first backup until the rollout the driver itself triggered, key the archive prefix by instance, re-read the cluster after a restore.
- **Why it was accepted.** Each was small, tested, fixed a real failure, and was reasonable given the one before.
- **What it was.** From one PR, only one thing was visible: the change repaired the project's own previous step. The questionable decisions were two early ones, which none of the later diffs contained.
- **How it ended.** The pattern surfaced only when the series was read together, as a series review.

## 4. Two accepted designs on the same fields

- **In the PR.** A platform-wide defaults mechanism, keyed by application type, that copies operator values into a new instance at creation. Its documented example put one operating system's image source and registry mirrors into every new worker pool.
- **Why it looked right.** The mechanism was generic and well tested, its design was accepted, and the review checked the code against that design. The operating system was named only in an example, which the reviewer read as illustration.
- **What it was.** Another accepted design, merged before the code, made worker pools multi-OS and moved OS settings to a class that a pool value overrides. Once copied, the platform's value could not be told from a tenant's choice: it overrode the class and was refused on a pool of another OS. Neither design mentioned the other.
- **How it ended.** After merge and before any release, the owner judged it a contract tying the product to one OS, and reopened which layer owns OS settings.

## 5. The doubt that was wrong

- **In the PR.** A restore controller refused to proceed when it found an `-orig` volume left by an earlier restore job of the same name.
- **Why the reviewer doubted it.** The refusal looked like machinery guarding a collision the controller itself created; keying the suffix on the job's UID seemed to make it unnecessary.
- **What it was.** The suffix hash is 16 bits and `-orig` volumes accumulate; without the refusal, a collision deletes a live disk.
- **How it ended.** The rework that tried the simpler version found this, and the refusal stayed. The doubt was reproducible across runs and wrong; only execution refuted it.
