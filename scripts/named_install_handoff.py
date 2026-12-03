"""Serialize preparation attempts and retain immutable private journal records."""

import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from .control_plane_release import CLUSTER_NAME, CLUSTER_UID, SHA256, mapping, string
from .named_install_substrate import record, require_fields

STEPS = (
    "bucket",
    "keycloak-database",
    "database-roles",
    "migration",
    "schema-qualification",
    "runtime-grants",
    "execution-registry",
)
DB_STEPS = frozenset(STEPS[1:6])
CONFIG_STEPS = {"bucket", "schema-qualification", "runtime-grants"}
ROLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,95}")
ATTEMPT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
JOURNAL_FILE = re.compile(r"record-[0-9]{4}\.json")
MAX_RECORDS = 100


def encoded(value: dict) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
    )


def digest(value: dict) -> str:
    return hashlib.sha256(encoded(value)).hexdigest()


def write_record(path: Path, value: dict, *, label: str = "preparation record") -> str:
    """Flush an owner-only immutable record and its directory before reporting success."""
    body = encoded(value)
    write_bytes(path, body, label=label)
    return hashlib.sha256(body).hexdigest()


def write_bytes(path: Path, body: bytes, *, label: str) -> None:
    """Flush owner-only bytes at an unused path without replacing retained evidence."""
    try:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=".preparation-", delete=False
            ) as file:
                temporary = Path(file.name)
                file.write(body)
                file.flush()
                os.fsync(file.fileno())
            os.link(temporary, path, follow_symlinks=False)
        finally:
            if temporary is not None:
                with suppress(FileNotFoundError):
                    temporary.unlink()
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        raise ValueError(f"Cannot save private {label} {path.name}") from None


@contextmanager
def locked_handoff(path: Path) -> Iterator[None]:
    """Permit one command at a time in the authoritative handoff directory."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another command is using the private preparation handoff") from None
        yield
    finally:
        os.close(fd)


@dataclass
class Attempt:
    step: str
    id: str
    name: str
    manifest: str
    inputs: dict[str, str]
    uid: str | None = None

    def identity(self) -> dict:
        return {"step": self.step, "attemptID": self.id, "jobName": self.name}


@dataclass
class Journal:
    directory: Path
    binding: dict
    installer: str
    head: str
    length: int = 0
    pending: Attempt | None = None
    completed: list[tuple[Attempt, dict]] = field(default_factory=list)
    names: set[str] = field(default_factory=set)

    def next_step(self) -> str | None:
        return STEPS[len(self.completed)] if len(self.completed) < len(STEPS) else None

    def apply(self, event_type: str, data: dict) -> None:
        """Replay a validated transition into the current installer and attempt."""
        message = "Private preparation journal has an invalid transition"
        if event_type == "attempt":
            mapping(
                data,
                {"step", "attemptID", "jobName", "manifestSha256", "inputs"},
                "pending attempt",
            )
            if self.pending is not None or not self.next_step() or data["step"] != self.next_step():
                raise ValueError(message)
            attempt_id = string(data["attemptID"], ATTEMPT_ID, "preparation attempt ID")
            name = string(data["jobName"], CLUSTER_NAME, "preparation Job name")
            if name in self.names:
                raise ValueError(message)
            step = data["step"]
            fields = {"configMapUID", "configMapSha256"} if step in CONFIG_STEPS else set()
            if step in DB_STEPS:
                fields.update({"caUID", "caSha256", "tlsReceiptSha256"})
            if step == "migration":
                fields.add("schemaAbsenceSha256")
            inputs = mapping(data["inputs"], fields, f"recorded {step} inputs")
            for key, value in inputs.items():
                string(value, CLUSTER_UID if key.endswith("UID") else SHA256, f"recorded {key}")
            self.pending = Attempt(
                step,
                attempt_id,
                name,
                string(data["manifestSha256"], SHA256, "reviewed Job manifest digest"),
                dict(inputs),
            )
            self.names.add(name)
        elif event_type == "transfer":
            mapping(data, {"from", "to", "decisionSha256"}, "installer transfer")
            if self.installer != data["from"] or self.installer == data["to"]:
                raise ValueError(message)
            string(data["decisionSha256"], SHA256, "transfer approval digest")
            self.installer = string(data["to"], ROLE_NAME, "incoming installer")
        else:
            pending = self.pending
            if pending is None:
                raise ValueError(message)
            identity = pending.identity()
            require_fields(data, identity, message)
            if event_type == "acknowledged":
                fields = set(identity) | {"jobUID"}
                if "decisionSha256" in data:
                    fields.add("decisionSha256")
                    string(data["decisionSha256"], SHA256, "owner resolution digest")
                mapping(data, fields, "confirmed Job")
                if pending.uid is not None:
                    raise ValueError(message)
                pending.uid = string(data["jobUID"], CLUSTER_UID, "confirmed Job UID")
            elif event_type == "no-effects":
                mapping(data, set(identity) | {"decisionSha256"}, "no-effects decision")
                string(data["decisionSha256"], SHA256, "owner resolution digest")
                if pending.uid is not None:
                    raise ValueError(message)
                self.pending = None
            elif event_type == "verified":
                mapping(
                    data,
                    set(identity) | {"jobUID", "podUID", "images", "result"},
                    "verified Job result",
                )
                if pending.uid is None or data["jobUID"] != pending.uid:
                    raise ValueError(message)
                string(data["podUID"], CLUSTER_UID, "verified Job Pod UID")
                self.completed.append((pending, data))
                self.pending = None
            else:
                raise ValueError(message)

    def append(self, event_type: str, data: dict) -> None:
        if self.length >= MAX_RECORDS:
            raise ValueError("Private preparation journal is full and requires owner review")
        document = self.binding | {"previousSha256": self.head, "action": event_type, "data": data}
        path = self.directory / f"record-{self.length + 1:04d}.json"
        # A failed durable write aborts this invocation before any subsequent Job create.
        self.apply(event_type, data)
        self.head = write_record(path, document)
        self.length += 1


def open_journal(directory: Path, binding: dict, installer: str, initial_head: str) -> Journal:
    """Reconstruct installer ownership, attempts and observed results before live access."""
    if not directory.is_dir() or directory.absolute() != directory.resolve(strict=True):
        raise ValueError("Missing or invalid private preparation journal directory")
    journal = Journal(directory, binding, installer, initial_head)
    paths = sorted(path for path in directory.iterdir() if JOURNAL_FILE.fullmatch(path.name))
    if len(paths) > MAX_RECORDS:
        raise ValueError("Private preparation journal exceeds the record limit")
    for number, path in enumerate(paths, start=1):
        if path.name != f"record-{number:04d}.json" or path.is_symlink():
            raise ValueError("Private preparation journal has a gap or redirected record")
        document, record_digest = record(path, "preparation journal record")
        message = (
            "Private preparation journal differs from the approved binding or recorded history"
        )
        require_fields(document, binding | {"previousSha256": journal.head}, message)
        mapping(document, set(binding) | {"previousSha256", "action", "data"}, "journal record")
        journal.apply(document["action"], document["data"])
        journal.head = record_digest
        journal.length = number
    return journal
