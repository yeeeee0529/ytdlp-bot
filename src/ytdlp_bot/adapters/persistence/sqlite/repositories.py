"""SQLite implementations of repository ports."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime

import aiosqlite

from ytdlp_bot.adapters.persistence.sqlite.mappers import (
    artifact_from_row,
    dt_to_ms,
    job_from_row,
    job_to_context_json,
    ms_to_dt,
    progress_to_json,
)
from ytdlp_bot.domain.enums import (
    AccessMode,
    DeletionReason,
    FailureCode,
    JobState,
    Platform,
)
from ytdlp_bot.domain.identity import AccessDenial, ArtifactId, Identity, JobId, MessageReference
from ytdlp_bot.domain.jobs import Artifact, Job, JobPayload, RuntimeSetting
from ytdlp_bot.domain.progress import ProgressSnapshot
from ytdlp_bot.ports.results import Conflict, Ok, Result


class SqliteJobRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def create(self, job: Job) -> Job:
        await self._conn.execute(
            """
            INSERT INTO jobs (
              job_id, owner_platform, owner_user_id, request_mode, selected_preset,
              video_format, source_display, media_kind, state, completion_outcome, context_json,
              acknowledged_at, dispatchable, cancellation_requested,
              controller_instance_id, worker_instance_id, worker_lease_expires_at,
              last_worker_sequence, progress_json, warning_codes_json, error_code,
              error_detail, version, created_at, started_at, ready_at, terminal_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id.value,
                job.owner.platform.value,
                job.owner.user_id,
                job.request_mode.value,
                job.selected_preset,
                job.video_format.value if job.video_format else None,
                job.source_display,
                job.kind.value,
                job.state.value,
                job_to_context_json(job),
                dt_to_ms(job.acknowledged_at),
                1 if job.dispatchable else 0,
                1 if job.cancellation_requested else 0,
                job.worker_lease.controller_id if job.worker_lease else None,
                dt_to_ms(job.worker_lease.heartbeat_at) if job.worker_lease else None,
                job.last_event_sequence,
                progress_to_json(job.progress),
                json.dumps([w.value for w in job.warning_codes]),
                job.error_code.value if job.error_code else None,
                job.version,
                dt_to_ms(job.created_at) or 0,
                dt_to_ms(job.started_at),
                dt_to_ms(job.ready_at),
                dt_to_ms(job.terminal_at),
                dt_to_ms(job.updated_at) or dt_to_ms(job.created_at) or 0,
            ),
        )
        await self._conn.commit()
        loaded = await self.get(job.job_id)
        assert loaded is not None
        return loaded

    async def get(self, job_id: JobId) -> Job | None:
        cur = await self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id.value,))
        row = await cur.fetchone()
        return job_from_row(row) if row else None

    async def get_owned(self, job_id: JobId, owner: Identity) -> Job | None:
        cur = await self._conn.execute(
            """
            SELECT * FROM jobs
            WHERE job_id = ? AND owner_platform = ? AND owner_user_id = ?
            """,
            (job_id.value, owner.platform.value, owner.user_id),
        )
        row = await cur.fetchone()
        return job_from_row(row) if row else None

    async def list_owned_recent(self, owner: Identity, *, limit: int) -> Sequence[Job]:
        cur = await self._conn.execute(
            """
            SELECT * FROM jobs
            WHERE owner_platform = ? AND owner_user_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (owner.platform.value, owner.user_id, limit),
        )
        rows = await cur.fetchall()
        return [job_from_row(r) for r in rows]

    async def claim_next(
        self,
        *,
        controller_id: str,
        now: datetime,
        expected_states: Sequence[JobState],
    ) -> Job | None:
        states = [s.value for s in expected_states]
        placeholders = ",".join("?" * len(states))
        cur = await self._conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE state IN ({placeholders})
              AND dispatchable = 1
              AND cancellation_requested = 0
            ORDER BY created_at ASC, job_id ASC
            LIMIT 1
            """,
            tuple(states),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        job_id = str(row["job_id"])
        version = int(row["version"])
        now_ms = dt_to_ms(now) or 0
        cur = await self._conn.execute(
            """
            UPDATE jobs
            SET state = 'inspecting',
                version = version + 1,
                controller_instance_id = ?,
                worker_lease_expires_at = ?,
                started_at = COALESCE(started_at, ?),
                updated_at = ?
            WHERE job_id = ? AND version = ? AND state = 'queued' AND dispatchable = 1
            """,
            (controller_id, now_ms, now_ms, now_ms, job_id, version),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            return None
        return await self.get(JobId(job_id))

    async def request_cancellation(self, job_id: JobId, *, expected_version: int) -> Result[Job]:
        job = await self.get(job_id)
        if job is None or job.version != expected_version:
            return Conflict(
                expected_version=expected_version,
                actual_version=job.version if job else None,
            )
        if job.cancellation_requested:
            return Ok(job)
        cur = await self._conn.execute(
            """
            UPDATE jobs
            SET cancellation_requested = 1,
                state = CASE WHEN state = 'queued' THEN 'cancelling' ELSE 'cancelling' END,
                version = version + 1,
                updated_at = updated_at
            WHERE job_id = ? AND version = ?
            """,
            (job_id.value, expected_version),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            return Conflict(expected_version=expected_version)
        loaded = await self.get(job_id)
        assert loaded is not None
        return Ok(loaded)

    async def transition(
        self,
        job_id: JobId,
        *,
        expected_version: int,
        new_state: JobState,
        error_code: FailureCode | None = None,
    ) -> Result[Job]:
        cur = await self._conn.execute(
            """
            UPDATE jobs
            SET state = ?,
                error_code = COALESCE(?, error_code),
                version = version + 1,
                updated_at = updated_at
            WHERE job_id = ? AND version = ?
            """,
            (
                new_state.value,
                error_code.value if error_code else None,
                job_id.value,
                expected_version,
            ),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            job = await self.get(job_id)
            return Conflict(
                expected_version=expected_version,
                actual_version=job.version if job else None,
            )
        loaded = await self.get(job_id)
        assert loaded is not None
        return Ok(loaded)

    async def update_progress_snapshot(
        self,
        job_id: JobId,
        *,
        expected_version: int,
        progress: ProgressSnapshot,
    ) -> Result[Job]:
        cur = await self._conn.execute(
            """
            UPDATE jobs
            SET progress_json = ?,
                last_worker_sequence = ?,
                version = version + 1
            WHERE job_id = ? AND version = ?
            """,
            (
                progress_to_json(progress),
                progress.source_sequence,
                job_id.value,
                expected_version,
            ),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            job = await self.get(job_id)
            return Conflict(
                expected_version=expected_version,
                actual_version=job.version if job else None,
            )
        loaded = await self.get(job_id)
        assert loaded is not None
        return Ok(loaded)

    async def attach_message_reference(
        self,
        job_id: JobId,
        *,
        expected_version: int,
        message_reference: MessageReference,
        acknowledged_at: datetime,
    ) -> Result[Job]:
        job = await self.get(job_id)
        if job is None or job.version != expected_version:
            return Conflict(
                expected_version=expected_version,
                actual_version=job.version if job else None,
            )
        updated = job.with_updates(
            message_reference=message_reference,
            acknowledged_at=acknowledged_at,
            dispatchable=True,
            version=job.version + 1,
        )
        cur = await self._conn.execute(
            """
            UPDATE jobs
            SET context_json = ?,
                acknowledged_at = ?,
                dispatchable = 1,
                version = version + 1
            WHERE job_id = ? AND version = ?
            """,
            (
                job_to_context_json(updated),
                dt_to_ms(acknowledged_at),
                job_id.value,
                expected_version,
            ),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            return Conflict(expected_version=expected_version)
        loaded = await self.get(job_id)
        assert loaded is not None
        return Ok(loaded)

    async def purge(self, job_id: JobId) -> None:
        await self._conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id.value,))
        await self._conn.commit()


class SqliteJobPayloadRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def put(self, payload: JobPayload) -> None:
        await self._conn.execute(
            """
            INSERT INTO job_payloads(job_id, source_url, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET source_url = excluded.source_url
            """,
            (payload.job_id.value, payload.source_url, dt_to_ms(payload.created_at) or 0),
        )
        await self._conn.commit()

    async def get(self, job_id: JobId) -> JobPayload | None:
        cur = await self._conn.execute(
            "SELECT job_id, source_url, created_at FROM job_payloads WHERE job_id = ?",
            (job_id.value,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        from ytdlp_bot.adapters.persistence.sqlite.mappers import ms_to_dt

        return JobPayload(
            job_id=JobId(str(row["job_id"])),
            source_url=str(row["source_url"]),
            created_at=ms_to_dt(row["created_at"]) or datetime.fromtimestamp(0),
        )

    async def delete(self, job_id: JobId) -> None:
        await self._conn.execute("DELETE FROM job_payloads WHERE job_id = ?", (job_id.value,))
        await self._conn.commit()


class SqliteArtifactRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def create_available(self, artifact: Artifact) -> Artifact:
        await self._conn.execute(
            """
            INSERT INTO artifacts (
              artifact_id, job_id, storage_key, display_name, media_type, byte_size,
              access_state, deletion_reason, token_version, ready_at, expires_at,
              deletion_attempts, next_deletion_attempt_at, last_deletion_error,
              deleted_at, updated_at, version
            ) VALUES (?, ?, ?, ?, ?, ?, 'available', NULL, ?, ?, ?, 0, NULL, NULL, NULL, ?, ?)
            """,
            (
                artifact.artifact_id.value,
                artifact.job_id.value,
                artifact.storage_key,
                artifact.display_name,
                artifact.media_type.value,
                artifact.byte_size,
                artifact.token_version,
                dt_to_ms(artifact.ready_at),
                dt_to_ms(artifact.expires_at),
                dt_to_ms(artifact.ready_at),
                artifact.version,
            ),
        )
        await self._conn.execute(
            """
            UPDATE service_state
            SET artifact_catalog_revision = artifact_catalog_revision + 1,
                updated_at = ?
            WHERE singleton = 1
            """,
            (dt_to_ms(artifact.ready_at),),
        )
        await self._conn.commit()
        loaded = await self.get(artifact.artifact_id)
        assert loaded is not None
        return loaded

    async def get(self, artifact_id: ArtifactId) -> Artifact | None:
        cur = await self._conn.execute(
            "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id.value,)
        )
        row = await cur.fetchone()
        return artifact_from_row(row) if row else None

    async def get_for_job(self, job_id: JobId) -> Artifact | None:
        cur = await self._conn.execute("SELECT * FROM artifacts WHERE job_id = ?", (job_id.value,))
        row = await cur.fetchone()
        return artifact_from_row(row) if row else None

    async def mark_deletion_pending(
        self,
        artifact_id: ArtifactId,
        *,
        expected_version: int,
        reason: DeletionReason,
        now: datetime,
    ) -> Result[Artifact]:
        cur = await self._conn.execute(
            """
            UPDATE artifacts
            SET access_state = 'deletion_pending',
                deletion_reason = ?,
                token_version = token_version + 1,
                version = version + 1,
                updated_at = ?
            WHERE artifact_id = ? AND version = ? AND access_state = 'available'
            """,
            (reason.value, dt_to_ms(now), artifact_id.value, expected_version),
        )
        if cur.rowcount == 1:
            await self._conn.execute(
                """
                UPDATE service_state
                SET artifact_catalog_revision = artifact_catalog_revision + 1,
                    storage_epoch = storage_epoch + 1,
                    updated_at = ?
                WHERE singleton = 1
                """,
                (dt_to_ms(now),),
            )
        await self._conn.commit()
        if cur.rowcount != 1:
            art = await self.get(artifact_id)
            return Conflict(
                expected_version=expected_version,
                actual_version=art.version if art else None,
            )
        loaded = await self.get(artifact_id)
        assert loaded is not None
        return Ok(loaded)

    async def finish_deletion(
        self,
        artifact_id: ArtifactId,
        *,
        expected_version: int,
        now: datetime,
    ) -> Result[Artifact]:
        cur = await self._conn.execute(
            """
            UPDATE artifacts
            SET access_state = 'deleted',
                deleted_at = ?,
                version = version + 1,
                updated_at = ?
            WHERE artifact_id = ? AND version = ?
              AND access_state = 'deletion_pending'
            """,
            (dt_to_ms(now), dt_to_ms(now), artifact_id.value, expected_version),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            art = await self.get(artifact_id)
            return Conflict(
                expected_version=expected_version,
                actual_version=art.version if art else None,
            )
        loaded = await self.get(artifact_id)
        assert loaded is not None
        return Ok(loaded)

    async def schedule_deletion_retry(
        self,
        artifact_id: ArtifactId,
        *,
        expected_version: int,
        next_attempt_at: datetime,
        error: str,
    ) -> Result[Artifact]:
        cur = await self._conn.execute(
            """
            UPDATE artifacts
            SET deletion_attempts = deletion_attempts + 1,
                next_deletion_attempt_at = ?,
                last_deletion_error = ?,
                version = version + 1
            WHERE artifact_id = ? AND version = ?
            """,
            (dt_to_ms(next_attempt_at), error[:256], artifact_id.value, expected_version),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            art = await self.get(artifact_id)
            return Conflict(
                expected_version=expected_version,
                actual_version=art.version if art else None,
            )
        loaded = await self.get(artifact_id)
        assert loaded is not None
        return Ok(loaded)

    async def increment_token_version(
        self, artifact_id: ArtifactId, *, expected_version: int
    ) -> Result[Artifact]:
        cur = await self._conn.execute(
            """
            UPDATE artifacts
            SET token_version = token_version + 1,
                version = version + 1
            WHERE artifact_id = ? AND version = ?
            """,
            (artifact_id.value, expected_version),
        )
        await self._conn.commit()
        if cur.rowcount != 1:
            art = await self.get(artifact_id)
            return Conflict(
                expected_version=expected_version,
                actual_version=art.version if art else None,
            )
        loaded = await self.get(artifact_id)
        assert loaded is not None
        return Ok(loaded)

    async def purge_tombstone(self, artifact_id: ArtifactId) -> None:
        await self._conn.execute(
            "DELETE FROM artifacts WHERE artifact_id = ? AND access_state = 'deleted'",
            (artifact_id.value,),
        )
        await self._conn.commit()

    async def list_expired(self, *, now: datetime, limit: int) -> Sequence[Artifact]:
        cur = await self._conn.execute(
            """
            SELECT * FROM artifacts
            WHERE access_state = 'available' AND expires_at <= ?
            ORDER BY expires_at ASC, artifact_id ASC
            LIMIT ?
            """,
            (dt_to_ms(now), limit),
        )
        return [artifact_from_row(r) for r in await cur.fetchall()]

    async def list_eviction_candidates(self, *, now: datetime, limit: int) -> Sequence[Artifact]:
        cur = await self._conn.execute(
            """
            SELECT * FROM artifacts
            WHERE access_state = 'available' AND expires_at > ?
            ORDER BY ready_at ASC, artifact_id ASC
            LIMIT ?
            """,
            (dt_to_ms(now), limit),
        )
        return [artifact_from_row(r) for r in await cur.fetchall()]

    async def list_deletion_pending(self, *, limit: int) -> Sequence[Artifact]:
        cur = await self._conn.execute(
            """
            SELECT * FROM artifacts
            WHERE access_state = 'deletion_pending'
            ORDER BY next_deletion_attempt_at ASC NULLS FIRST
            LIMIT ?
            """,
            (limit,),
        )
        return [artifact_from_row(r) for r in await cur.fetchall()]


class SqliteSettingsRepository:
    def __init__(self, conn: aiosqlite.Connection, defaults: dict[str, object]) -> None:
        self._conn = conn
        self._defaults = dict(defaults)

    async def effective_values(self) -> dict[str, object]:
        out = dict(self._defaults)
        cur = await self._conn.execute("SELECT setting_key, value_json FROM runtime_settings")
        for row in await cur.fetchall():
            out[str(row["setting_key"])] = json.loads(row["value_json"])
        return out

    async def set_override(
        self, key: str, value: object, *, updated_by: Identity, now: datetime
    ) -> RuntimeSetting:
        await self._conn.execute(
            """
            INSERT INTO runtime_settings(
              setting_key, value_json, revision, updated_by_platform,
              updated_by_user_id, updated_at
            ) VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
              value_json = excluded.value_json,
              revision = runtime_settings.revision + 1,
              updated_by_platform = excluded.updated_by_platform,
              updated_by_user_id = excluded.updated_by_user_id,
              updated_at = excluded.updated_at
            """,
            (
                key,
                json.dumps(value),
                updated_by.platform.value,
                updated_by.user_id,
                dt_to_ms(now),
            ),
        )
        await self._conn.execute(
            """
            UPDATE service_state
            SET settings_revision = settings_revision + 1, updated_at = ?
            WHERE singleton = 1
            """,
            (dt_to_ms(now),),
        )
        await self._conn.commit()
        return RuntimeSetting(key=key, value=value, updated_at=now, updated_by=updated_by)

    async def reset_override(self, key: str, *, updated_by: Identity, now: datetime) -> None:
        await self._conn.execute("DELETE FROM runtime_settings WHERE setting_key = ?", (key,))
        await self._conn.execute(
            """
            UPDATE service_state
            SET settings_revision = settings_revision + 1, updated_at = ?
            WHERE singleton = 1
            """,
            (dt_to_ms(now),),
        )
        await self._conn.commit()

    async def compare_and_set(
        self,
        key: str,
        *,
        expected: object,
        new_value: object,
        updated_by: Identity,
        now: datetime,
    ) -> Result[RuntimeSetting]:
        current = (await self.effective_values()).get(key)
        if current != expected:
            return Conflict(expected_version=0, message="value mismatch")
        setting = await self.set_override(key, new_value, updated_by=updated_by, now=now)
        return Ok(setting)


class SqliteAccessRepository:
    def __init__(self, conn: aiosqlite.Connection, initial_mode: AccessMode) -> None:
        self._conn = conn
        self._mode = initial_mode

    async def get_mode(self) -> AccessMode:
        values = await SqliteSettingsRepository(
            self._conn, {"access_mode": self._mode.value}
        ).effective_values()
        return AccessMode(str(values.get("access_mode", self._mode.value)))

    async def set_mode(self, mode: AccessMode, *, updated_by: Identity, now: datetime) -> None:
        repo = SqliteSettingsRepository(self._conn, {})
        await repo.set_override("access_mode", mode.value, updated_by=updated_by, now=now)
        self._mode = mode

    async def list_whitelist(self, *, platform: Platform | None = None) -> Sequence[Identity]:
        if platform is None:
            cur = await self._conn.execute(
                "SELECT platform, user_id FROM whitelist ORDER BY platform, user_id"
            )
        else:
            cur = await self._conn.execute(
                """
                SELECT platform, user_id FROM whitelist
                WHERE platform = ? ORDER BY user_id
                """,
                (platform.value,),
            )
        return [
            Identity(platform=Platform(r["platform"]), user_id=str(r["user_id"]))
            for r in await cur.fetchall()
        ]

    async def add_identity(self, identity: Identity, *, now: datetime) -> bool:
        cur = await self._conn.execute(
            """
            INSERT OR IGNORE INTO whitelist(
              platform, user_id, created_by_platform, created_by_user_id, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                identity.platform.value,
                identity.user_id,
                identity.platform.value,
                identity.user_id,
                dt_to_ms(now),
            ),
        )
        await self._conn.commit()
        return cur.rowcount == 1

    async def remove_identity(self, identity: Identity) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM whitelist WHERE platform = ? AND user_id = ?",
            (identity.platform.value, identity.user_id),
        )
        await self._conn.commit()
        return cur.rowcount == 1


class SqliteAccessDenialRepository:
    """Persists unauthorized identities for short-lived admin review."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def record(
        self,
        identity: Identity,
        *,
        now: datetime,
        command: str | None = None,
    ) -> None:
        now_ms = dt_to_ms(now)
        cmd = (command or "")[:32] or None
        await self._conn.execute(
            """
            INSERT INTO access_denials(
              platform, user_id, first_seen_at, last_seen_at, attempt_count, last_command
            ) VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(platform, user_id) DO UPDATE SET
              last_seen_at = excluded.last_seen_at,
              attempt_count = access_denials.attempt_count + 1,
              last_command = COALESCE(excluded.last_command, access_denials.last_command)
            """,
            (
                identity.platform.value,
                identity.user_id,
                now_ms,
                now_ms,
                cmd,
            ),
        )
        await self._conn.commit()

    async def list_recent(self, *, limit: int = 20) -> Sequence[AccessDenial]:
        cur = await self._conn.execute(
            """
            SELECT platform, user_id, first_seen_at, last_seen_at, attempt_count, last_command
            FROM access_denials
            ORDER BY last_seen_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 50)),),
        )
        rows = await cur.fetchall()
        out: list[AccessDenial] = []
        for row in rows:
            first = ms_to_dt(int(row["first_seen_at"]))
            last = ms_to_dt(int(row["last_seen_at"]))
            if first is None or last is None:
                continue
            out.append(
                AccessDenial(
                    identity=Identity(
                        platform=Platform(str(row["platform"])),
                        user_id=str(row["user_id"]),
                    ),
                    first_seen_at=first,
                    last_seen_at=last,
                    attempt_count=int(row["attempt_count"]),
                    last_command=(
                        str(row["last_command"]) if row["last_command"] is not None else None
                    ),
                )
            )
        return out

    async def clear(self, identity: Identity) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM access_denials WHERE platform = ? AND user_id = ?",
            (identity.platform.value, identity.user_id),
        )
        await self._conn.commit()
        return cur.rowcount == 1

    async def purge_older_than(self, *, cutoff: datetime) -> int:
        cur = await self._conn.execute(
            "DELETE FROM access_denials WHERE last_seen_at < ?",
            (dt_to_ms(cutoff),),
        )
        await self._conn.commit()
        return int(cur.rowcount or 0)


class SqliteCapacityRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def reserve(self, job_id: JobId, bytes_: int, *, now: datetime) -> Result[int]:
        from ytdlp_bot.ports.results import Ok

        await self._conn.execute(
            """
            INSERT INTO capacity_reservations(
              job_id, reserved_bytes, observed_workspace_bytes,
              controller_instance_id, expires_at, updated_at
            ) VALUES (?, ?, 0, 'controller', ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
              reserved_bytes = capacity_reservations.reserved_bytes + excluded.reserved_bytes,
              updated_at = excluded.updated_at
            """,
            (job_id.value, bytes_, dt_to_ms(now), dt_to_ms(now)),
        )
        await self._conn.execute(
            """
            UPDATE service_state
            SET storage_accounting_revision = storage_accounting_revision + 1,
                updated_at = ?
            WHERE singleton = 1
            """,
            (dt_to_ms(now),),
        )
        await self._conn.commit()
        total = await self.sum_reservations()
        return Ok(total)

    async def adjust(self, job_id: JobId, bytes_: int, *, now: datetime) -> Result[int]:
        from ytdlp_bot.ports.results import Ok

        await self._conn.execute(
            """
            UPDATE capacity_reservations
            SET reserved_bytes = MAX(0, reserved_bytes + ?),
                updated_at = ?
            WHERE job_id = ?
            """,
            (bytes_, dt_to_ms(now), job_id.value),
        )
        await self._conn.commit()
        cur = await self._conn.execute(
            "SELECT reserved_bytes FROM capacity_reservations WHERE job_id = ?",
            (job_id.value,),
        )
        row = await cur.fetchone()
        return Ok(int(row[0]) if row else 0)

    async def heartbeat(self, job_id: JobId, *, now: datetime) -> None:
        await self._conn.execute(
            "UPDATE capacity_reservations SET updated_at = ? WHERE job_id = ?",
            (dt_to_ms(now), job_id.value),
        )
        await self._conn.commit()

    async def release(self, job_id: JobId) -> None:
        await self._conn.execute(
            "DELETE FROM capacity_reservations WHERE job_id = ?", (job_id.value,)
        )
        await self._conn.commit()

    async def sum_reservations(self) -> int:
        cur = await self._conn.execute(
            "SELECT COALESCE(SUM(reserved_bytes), 0) FROM capacity_reservations"
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def clear_stale(self, *, older_than: datetime) -> int:
        cur = await self._conn.execute(
            "DELETE FROM capacity_reservations WHERE updated_at < ?",
            (dt_to_ms(older_than),),
        )
        await self._conn.commit()
        return cur.rowcount


def _confirmation_digest(confirmation_id: str) -> bytes:
    """Store only SHA-256 digest of the opaque confirmation ID (never the raw ID)."""
    return hashlib.sha256(confirmation_id.encode("utf-8")).digest()


class SqliteAdminConfirmationRepository:
    """Durable one-time capacity confirmation store (ADM-07/08)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def _service_revisions(self) -> tuple[int, int]:
        cur = await self._conn.execute(
            """
            SELECT settings_revision, storage_epoch
            FROM service_state WHERE singleton = 1
            """
        )
        row = await cur.fetchone()
        if row is None:
            return 0, 0
        return int(row[0]), int(row[1])

    async def create(
        self,
        confirmation_id: str,
        *,
        action_fingerprint: str,
        owner: Identity,
        expires_at: datetime,
        projected_snapshot: str,
        action: str = "capacity_set",
        projected_count: int = 0,
        projected_bytes: int = 0,
    ) -> None:
        if action not in {"capacity_set", "capacity_reset"}:
            action = "capacity_set"
        digest = _confirmation_digest(confirmation_id)
        settings_revision, storage_epoch = await self._service_revisions()
        payload = {
            "fingerprint": action_fingerprint,
            "snapshot": projected_snapshot,
        }
        exp_ms = dt_to_ms(expires_at) or 0
        # Port has no separate "now"; assume default 60s TTL for created_at ordering.
        created_ms = max(0, exp_ms - 60_000)
        await self._conn.execute(
            """
            INSERT INTO admin_confirmations (
              confirmation_digest, admin_platform, admin_user_id, action,
              payload_json, settings_revision, storage_epoch,
              projected_count, projected_bytes, expires_at, consumed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                digest,
                owner.platform.value,
                owner.user_id,
                action,
                json.dumps(payload, separators=(",", ":")),
                settings_revision,
                storage_epoch,
                projected_count,
                projected_bytes,
                exp_ms,
                created_ms,
            ),
        )
        await self._conn.commit()

    async def consume_if_matching(
        self,
        confirmation_id: str,
        *,
        action_fingerprint: str,
        owner: Identity,
        now: datetime,
        projected_snapshot: str,
    ) -> bool:
        digest = _confirmation_digest(confirmation_id)
        now_ms = dt_to_ms(now) or 0
        cur = await self._conn.execute(
            """
            SELECT admin_platform, admin_user_id, payload_json, expires_at, consumed_at,
                   settings_revision, storage_epoch
            FROM admin_confirmations
            WHERE confirmation_digest = ?
            """,
            (digest,),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        if row["consumed_at"] is not None:
            return False
        if int(row["expires_at"]) < now_ms:
            return False
        if (
            str(row["admin_platform"]) != owner.platform.value
            or str(row["admin_user_id"]) != owner.user_id
        ):
            return False
        try:
            payload = json.loads(str(row["payload_json"]))
        except json.JSONDecodeError:
            return False
        if not isinstance(payload, dict):
            return False
        if payload.get("fingerprint") != action_fingerprint:
            return False
        if payload.get("snapshot") != projected_snapshot:
            return False
        # Invalidate when settings/storage epoch moved since create.
        settings_revision, storage_epoch = await self._service_revisions()
        if int(row["settings_revision"]) != settings_revision:
            return False
        if int(row["storage_epoch"]) != storage_epoch:
            return False
        # Atomic one-time consume: only if still unconsumed.
        cur = await self._conn.execute(
            """
            UPDATE admin_confirmations
            SET consumed_at = ?
            WHERE confirmation_digest = ? AND consumed_at IS NULL
            """,
            (now_ms, digest),
        )
        await self._conn.commit()
        return cur.rowcount == 1

    async def purge_expired(self, *, now: datetime) -> int:
        now_ms = dt_to_ms(now) or 0
        cur = await self._conn.execute(
            """
            DELETE FROM admin_confirmations
            WHERE expires_at < ? OR (consumed_at IS NOT NULL AND consumed_at < ?)
            """,
            (now_ms, now_ms),
        )
        await self._conn.commit()
        return int(cur.rowcount)

    async def raw_row_count(self) -> int:
        cur = await self._conn.execute("SELECT COUNT(*) FROM admin_confirmations")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def digests(self) -> list[bytes]:
        cur = await self._conn.execute("SELECT confirmation_digest FROM admin_confirmations")
        rows = await cur.fetchall()
        return [bytes(r[0]) for r in rows]
