"""Revisioned configuration store.

Model (deliberately simple and auditable on an appliance):

  <root>/candidate.json    scratch edit buffer
  <root>/committed/        immutable revisions, 000001.json, 000002.json ...
  <root>/current           text file naming the active revision
  <root>/journal.jsonl     append-only audit log (who/what/when)
  <root>/.lock             advisory lock coordinating processes

commit() validates, writes the next revision, points `current` at it and optionally
runs an apply callback (the render+reload step). If the callback raises, `current`
is restored to the previous revision before the error propagates — so a bad config
never leaves the box active.

Concurrency: the CLI and the management API share an advisory file lock on
`<root>/.lock`. Writers take it exclusively and readers take it in shared mode.
Calls on the same Store instance serialize across threads and can nest in one thread.
"""
from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import schema


class StoreError(RuntimeError):
    pass


def _persistable(doc: dict) -> dict:
    """A copy safe to serialize. schema.validate annotates its input with
    ``_warnings``; that annotation is not configuration and must not land in
    the candidate or a revision. The copy leaves the caller's object — and so
    the apply callback, which receives the validated document — untouched.
    """
    return {key: value for key, value in doc.items() if key != "_warnings"}


class Store:
    def __init__(self, root: Path, apply=None, clock=time.time, runtime_apply=None):
        self.root = Path(root)
        self.apply = apply
        # Optional runtime apply callback. It receives (document, revision,
        # previous_revision) while the store lock is held. A privileged worker
        # must use these revision IDs directly and must not reacquire this lock.
        self.runtime_apply = runtime_apply
        self.last_runtime_result = None
        self.clock = clock
        self.committed = self.root / "committed"
        self.committed.mkdir(parents=True, exist_ok=True)
        self._thread_lock = threading.RLock()
        self._lock_mode = None

    # -- locking -------------------------------------------------------------
    @contextmanager
    def _lock(self, exclusive: bool):
        """Advisory cross-process lock, re-entrant for the owning thread."""
        with self._thread_lock:
            if self._lock_mode is not None:
                if exclusive and not self._lock_mode:
                    raise StoreError("cannot write while holding a shared store lock")
                yield
                return
            with (self.root / ".lock").open("a+") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                self._lock_mode = exclusive
                try:
                    yield
                finally:
                    self._lock_mode = None

    # -- paths ---------------------------------------------------------------
    @property
    def candidate_path(self) -> Path:
        return self.root / "candidate.json"

    @property
    def current_path(self) -> Path:
        return self.root / "current"

    def revision_path(self, rev: int) -> Path:
        return self.committed / f"{rev:06d}.json"

    # -- revisions -----------------------------------------------------------
    def revisions(self) -> list[int]:
        with self._lock(exclusive=False):
            return sorted(int(p.stem) for p in self.committed.glob("*.json"))

    def current(self) -> int | None:
        with self._lock(exclusive=False):
            if not self.current_path.exists():
                return None
            return int(self.current_path.read_text().strip())

    def set_current(self, rev: int) -> None:
        with self._lock(exclusive=True):
            tmp = self.current_path.with_suffix(".tmp")
            tmp.write_text(f"{rev}\n")
            tmp.chmod(0o600)
            os.replace(tmp, self.current_path)

    def load(self, rev: int | None = None) -> dict:
        with self._lock(exclusive=False):
            rev = self.current() if rev is None else rev
            if rev is None:
                raise StoreError("no committed revision")
            return json.loads(self.revision_path(rev).read_text())

    # -- candidate lifecycle -------------------------------------------------
    def set_candidate(self, doc: dict) -> None:
        schema.validate(doc)  # fail fast, before anything is written
        with self._lock(exclusive=True):
            tmp = self.candidate_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(_persistable(doc), indent=2, sort_keys=True) + "\n")
            tmp.chmod(0o600)
            os.replace(tmp, self.candidate_path)

    def candidate(self) -> dict | None:
        with self._lock(exclusive=False):
            if not self.candidate_path.exists():
                return None
            return json.loads(self.candidate_path.read_text())

    def discard(self) -> None:
        with self._lock(exclusive=True):
            self.candidate_path.unlink(missing_ok=True)

    def commit(self, note: str = "") -> int:
        with self._lock(exclusive=True):
            if not self.candidate_path.exists():
                raise StoreError("nothing to commit (no candidate)")
            doc = json.loads(self.candidate_path.read_text())
            return self._commit_locked(doc, note)

    def commit_document(self, doc: dict, note: str = "") -> int:
        """Commit a supplied document without first replacing the shared candidate."""
        with self._lock(exclusive=True):
            return self._commit_locked(doc, note)

    def _commit_locked(self, doc: dict, note: str) -> int:
        schema.validate(doc)

        revs = self.revisions()
        next_rev = (revs[-1] + 1) if revs else 1
        dest = self.revision_path(next_rev)
        temp_revision = dest.with_suffix(".tmp")
        temp_revision.write_text(json.dumps(_persistable(doc), indent=2, sort_keys=True) + "\n")
        temp_revision.chmod(0o600)
        os.replace(temp_revision, dest)
        previous = self.current()
        self.set_current(next_rev)

        outcome = "committed"
        self.last_runtime_result = None
        if self.apply is not None or self.runtime_apply is not None:
            try:
                if self.apply is not None:
                    self.apply(doc, next_rev)
                if self.runtime_apply is not None:
                    self.last_runtime_result = self.runtime_apply(doc, next_rev, previous)
            except Exception as exc:  # roll back pointer, keep the revision file
                if previous is not None:
                    self.set_current(previous)
                else:
                    self.current_path.unlink(missing_ok=True)
                outcome = f"rejected: {exc}"
                self._journal("commit-rejected", next_rev, note, outcome)
                raise StoreError(f"apply failed, rolled back to {previous}: {exc}") from exc
        self.candidate_path.unlink(missing_ok=True)
        self._journal(outcome, next_rev, note, "")
        return next_rev

    def rollback(self, rev: int | None = None) -> int:
        with self._lock(exclusive=True):
            return self._rollback_locked(rev)

    def _rollback_locked(self, rev: int | None = None) -> int:
        revs = self.revisions()
        if not revs:
            raise StoreError("no revisions to roll back to")
        target = rev
        if target is None:
            active = self.current()
            if active is None:
                raise StoreError("no active revision to roll back from")
            rejected = set()
            for record in self.journal():
                if record["event"] == "commit-rejected":
                    rejected.add(record["rev"])
                elif record["event"] in ("committed", "rollback"):
                    rejected.discard(record["rev"])
            target = max((item for item in revs if item < active and item not in rejected),
                         default=active)
        if target not in revs:
            raise StoreError(f"unknown revision {target}")
        doc = json.loads(self.revision_path(target).read_text())
        previous = self.current()
        self.last_runtime_result = None
        try:
            if self.apply is not None:
                self.apply(doc, target)
            if self.runtime_apply is not None:
                self.last_runtime_result = self.runtime_apply(doc, target, previous)
        except Exception as exc:
            raise StoreError(f"rollback to revision {target} failed; active revision remains {previous}: {exc}") from exc
        self.set_current(target)
        self._journal("rollback", target, "", "")
        return target

    # -- audit ---------------------------------------------------------------
    def journal(self) -> list[dict]:
        with self._lock(exclusive=False):
            path = self.root / "journal.jsonl"
            if not path.exists():
                return []
            return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def _journal(self, event: str, rev: int, note: str, detail: str) -> None:
        record = {"ts": self.clock(), "event": event, "rev": rev, "note": note}
        if detail:
            record["detail"] = detail
        with (self.root / "journal.jsonl").open("a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
