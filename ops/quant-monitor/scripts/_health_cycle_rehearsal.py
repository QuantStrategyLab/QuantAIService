"""Q04 synthetic historical diagnosis rehearsal helpers for quant-monitor."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_OPERATIONAL_DIAGNOSIS_SOURCE_REPOSITORY = "QuantStrategyLab/QuantAIService"


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _rehearsal_subscription(client, subscription_id, operation):
    """Use the worker's existing exact-project subscription tools; never subscribe."""
    from ai_service.scenarios import ContractError

    reply = client.request("POST", "/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": operation, "arguments": {
            "project": _OPERATIONAL_DIAGNOSIS_SOURCE_REPOSITORY,
            "subscription_id": subscription_id,
        }},
    })
    if "error" in reply or reply.get("result", {}).get("isError"):
        raise ContractError("subscription operation rejected")
    record = reply["result"]["structuredContent"]
    if record.get("id") != subscription_id:
        raise ContractError("subscription identity mismatch")
    return record


def _rehearsal_creation(value):
    """Project only non-sensitive evidence fields; never serialize raw context."""
    from ai_service.scenarios import ContractError

    request, response = value["request"], value["response"]
    if set(request["arguments"]) != {"project"}:
        raise ContractError("subscription arguments must select exactly one project")
    safe = {
        **{key: value[key] for key in ("kind", "worker", "provider", "created_at", "expires_at")},
        "request": {"name": request["name"], "arguments": {"project": request["arguments"]["project"]},
                    "ttlMs": request.get("ttlMs"),
                    "delivery": {key: request["delivery"][key] for key in ("mode", "url")}},
        "response": {key: response[key] for key in ("id", "refreshBefore")},
    }
    leaves = [safe[key] for key in ("kind", "worker", "provider", "created_at", "expires_at")]
    leaves += [safe["request"]["name"], safe["request"]["arguments"]["project"]]
    leaves += list(safe["request"]["delivery"].values()) + list(safe["response"].values())
    if any(not isinstance(value, str) for value in leaves) or type(safe["request"]["ttlMs"]) is not int:
        raise ContractError("creation evidence fields must be scalar protocol values")
    return safe


class _RehearsalPaths:
    __slots__ = ("intent", "binding", "submitted", "claimed", "cancel", "verified")

    def __init__(
        self,
        *,
        intent: Path,
        binding: Path,
        submitted: Path,
        claimed: Path,
        cancel: Path,
        verified: Path,
    ) -> None:
        self.intent = intent
        self.binding = binding
        self.submitted = submitted
        self.claimed = claimed
        self.cancel = cancel
        self.verified = verified

    @classmethod
    def from_receipt(cls, path: Path) -> _RehearsalPaths:
        raw = str(path)
        return cls(
            intent=path,
            binding=Path(raw + ".binding"),
            submitted=Path(raw + ".submitted"),
            claimed=Path(raw + ".claimed"),
            cancel=Path(raw + ".cancel"),
            verified=Path(raw + ".verified"),
        )


class _RehearsalState:
    __slots__ = ("subscription_id", "result", "keep_subscription", "expires", "creation", "verified")

    def __init__(
        self,
        *,
        subscription_id: str,
        result: dict[str, Any],
        keep_subscription: bool = False,
        expires: datetime | None = None,
        creation: Mapping[str, Any] | None = None,
        verified: dict[str, Any] | None = None,
    ) -> None:
        self.subscription_id = subscription_id
        self.result = result
        self.keep_subscription = keep_subscription
        self.expires = expires
        self.creation = creation
        self.verified = verified


def _read_bound_receipt(receipt: Path, binding: Mapping[str, Any], contract_error: type[Exception]) -> dict[str, Any]:
    if receipt.is_symlink():
        raise contract_error("receipt must not be a symbolic link")
    value = json.loads(receipt.read_text())
    if any(value.get(key) != expected for key, expected in binding.items()):
        raise contract_error("receipt binds a different operation")
    return value


def _check_rehearsal_subscription(state: Mapping[str, Any], creation: Mapping[str, Any], contract_error: type[Exception]) -> None:
    if (state.get("created_at") != creation["created_at"]
            or state.get("expires_at") != creation["expires_at"]):
        raise contract_error("subscription readback is not this creation")


def _check_rehearsal_record(
    record: Mapping[str, Any],
    task_id: str,
    task: Any,
    binding: Mapping[str, Any],
    claimed_path: Path,
    *,
    expected_worker: str,
    expected_attempt: str,
    write_private: Callable[..., Any],
    digest: Callable[[Any], str],
    contract_error: type[Exception],
) -> Mapping[str, Any]:
    if (record.get("id") != task_id or record.get("owner") != task.spec["project"]
            or record.get("provider") != "dot" or type(record.get("revision")) is not int
            or record["revision"] != 1
            or not {"worker", "attempt"} <= record.keys()
            or digest(record.get("request")) != digest(task.request)):
        raise contract_error("task readback mismatch")
    seen = _read_bound_receipt(claimed_path, binding, contract_error) if claimed_path.exists() else None
    identity = {
        "task_id": task_id, "worker": record.get("worker"),
        "attempt": record.get("attempt"), "revision": record["revision"],
    }
    if seen is not None and any(seen.get(key) != value for key, value in identity.items()):
        raise contract_error("observed claim identity regressed")
    if (record.get("attempt"), record.get("worker")) == (None, None):
        if record["status"] not in {
            "queued", "submitting", "running", "outcome_unknown",
            "cancel_requested", "cancelled", "failed",
        }:
            raise contract_error("terminal output requires an actual claim")
    elif (record.get("attempt"), record.get("worker")) != (expected_attempt, expected_worker):
        raise contract_error("incomplete or wrong claim identity")
    elif seen is None:
        # Persist observed identity before accepting any later cancellation.
        write_private(claimed_path, {"status": "observed", **binding, **identity})
    return record


def _validate_q04_instance(loaded: Mapping[str, Any], contract_error: type[Exception]) -> None:
    if (loaded["project"] != _OPERATIONAL_DIAGNOSIS_SOURCE_REPOSITORY
            or loaded["template"] != "protocol_probe"
            or loaded["inputs"]["data_classification"] != "synthetic"
            or loaded["inputs"]["fields"].get("ttl_seconds") != 600
            or len(loaded["stages"]) != 1
            or loaded["stages"][0]["limits"]["timeout_seconds"] != 600):
        raise contract_error("Q04 requires its fixed project, synthetic probe and 600s limits")


def _validate_q04_subscription_creation(
    subscription_creation: Any,
    *,
    project: str,
    subscription_id: str,
    expected_worker: str,
    digest: Callable[[Any], str],
    contract_error: type[Exception],
) -> tuple[dict[str, Any], datetime]:
    creation = _rehearsal_creation(subscription_creation)
    request, response = creation["request"], creation["response"]
    expected_sub_id = "sub_" + digest([
        expected_worker, request["delivery"]["url"], "task.requested", request["arguments"]
    ])
    if (creation["kind"] != "offline.fixture" or creation["worker"] != expected_worker
            or creation["provider"] != "dot" or request["name"] != "task.requested"
            or request["arguments"] != {"project": project}
            or type(request.get("ttlMs")) is not int or request["ttlMs"] != 600000
            or request["delivery"]["mode"] != "webhook"
            or response["id"] != subscription_id
            or subscription_id != expected_sub_id
            or response["refreshBefore"] != creation["expires_at"]):
        raise contract_error("Q04 subscription creation evidence mismatch")
    expires = datetime.fromisoformat(creation["expires_at"].replace("Z", "+00:00"))
    created = datetime.fromisoformat(creation["created_at"].replace("Z", "+00:00"))
    if not 0 < (expires - created).total_seconds() <= 600:
        raise contract_error("Q04 subscription creation lifetime mismatch")
    return creation, expires


def _prepare_rehearsal_context(
    *,
    instance: Any,
    occurrence: Any,
    submitted_at: Any,
    receipt_path: Any,
    subscription_id: str,
    expected_worker: str,
    expected_attempt: str,
    subscription_creation: Any,
    load_instance: Callable[[Any], dict[str, Any]],
    prepare: Callable[..., Any],
    digest: Callable[[Any], str],
    contract_error: type[Exception],
) -> tuple[Any, dict[str, Any], dict[str, Any], datetime, datetime, _RehearsalPaths]:
    loaded = load_instance(instance)
    _validate_q04_instance(loaded, contract_error)
    task = prepare(
        loaded,
        {"schema_version": "synthetic.protocol-input.v1", "series": [100, 102, 99, 105], "no_order": True},
        occurrence=occurrence,
        submitted_at=submitted_at,
    )
    # This is evidence from the in-process subscription creation boundary,
    # not authentication of a native subscription or proof of live acceptance.
    creation, expires = _validate_q04_subscription_creation(
        subscription_creation,
        project=task.spec["project"],
        subscription_id=subscription_id,
        expected_worker=expected_worker,
        digest=digest,
        contract_error=contract_error,
    )
    binding = {
        "operation_key": task.spec["operation_key"],
        "request_sha256": digest(task.request),
        "project": task.spec["project"],
        "provider": "dot",
        "subscription_id": subscription_id,
        "expected_worker": expected_worker,
        "expected_attempt": expected_attempt,
        "subscription_creation": creation,
        "subscription_creation_sha256": digest(creation),
    }
    deadline = datetime.fromisoformat(task.spec["deadline"].replace("Z", "+00:00"))
    return task, creation, binding, deadline, expires, _RehearsalPaths.from_receipt(Path(receipt_path))


def _resolve_rehearsal_binding(
    paths: _RehearsalPaths,
    binding: Mapping[str, Any],
    state: _RehearsalState,
    *,
    write_private: Callable[..., Any],
    digest: Callable[[Any], str],
    contract_error: type[Exception],
) -> bool:
    # The immutable companion is complete/fsynced before any intent or submit.
    # Its existence never authorizes another submit, even if intent is lost.
    state.result = {"status": "deferred", "reason": "submit_outcome_unknown", "binding_unknown": True}
    state.keep_subscription = True
    fresh_binding = False
    try:
        if not paths.binding.exists() and (paths.intent.exists() or paths.submitted.exists()):
            raise contract_error("existing receipt has no immutable original binding")
        write_private(paths.binding, {"binding": binding, "binding_sha256": digest(binding)})
        fresh_binding = True
    except FileExistsError:
        pass
    if paths.binding.is_symlink():
        raise contract_error("binding receipt must not be a symbolic link")
    envelope = json.loads(paths.binding.read_text())
    original = {key: envelope["binding"][key] for key in binding}
    original["subscription_creation"] = _rehearsal_creation(original["subscription_creation"])
    if (any(not isinstance(value, str) for key, value in original.items() if key != "subscription_creation")
            or digest(original) != envelope["binding_sha256"]
            or original["project"] != _OPERATIONAL_DIAGNOSIS_SOURCE_REPOSITORY
            or original["provider"] != "dot"):
        raise contract_error("immutable binding receipt is incomplete or inconsistent")
    state.result = {"status": "deferred", "reason": "submit_outcome_unknown", **original}
    # Cleanup must keep using the persisted original scope after mismatched input.
    state.subscription_id = original["subscription_id"]
    state.creation = original["subscription_creation"]
    state.expires = datetime.fromisoformat(state.creation["expires_at"].replace("Z", "+00:00"))
    if original != binding:
        raise contract_error("current inputs do not match the immutable original binding")
    fresh = False
    if fresh_binding:
        try:
            write_private(paths.intent, {"status": "intent", **binding})
            fresh = True
        except FileExistsError:
            _read_bound_receipt(paths.intent, binding, contract_error)
    else:
        _read_bound_receipt(paths.intent, binding, contract_error)
    if fresh:
        state.keep_subscription = False  # Complete fresh intent; no submit attempted.
    return fresh


def _submit_rehearsal_task(
    client: Any,
    task: Any,
    binding: Mapping[str, Any],
    paths: _RehearsalPaths,
    state: _RehearsalState,
    sub_state: Mapping[str, Any],
    *,
    deadline: datetime,
    cancel: bool,
    end: bool,
    expected_worker: str,
    expected_attempt: str,
    write_private: Callable[..., Any],
    digest: Callable[[Any], str],
    submit: Callable[..., Any],
    contract_error: type[Exception],
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    now = (now_fn or (lambda: datetime.now(timezone.utc)))()
    if cancel or end or now >= deadline:
        raise contract_error("Q04 submission cancelled or expired")
    if sub_state["status"] != "active" or state.expires is None or now >= state.expires:
        raise contract_error("Q04 requires its still-active subscription")
    state.result = {"status": "deferred", "reason": "submit_outcome_unknown", **binding}
    state.keep_subscription = True
    record = submit(client, task)
    task_id = record.get("id")
    if not _is_nonempty_str(task_id):
        raise contract_error("task identity required")
    _check_rehearsal_record(
        record, task_id, task, binding, paths.claimed,
        expected_worker=expected_worker, expected_attempt=expected_attempt,
        write_private=write_private, digest=digest, contract_error=contract_error,
    )
    write_private(paths.submitted, {"status": record["status"], "task_id": task_id, **binding})


def _cancel_submitted_rehearsal(
    client: Any,
    task_id: str,
    task: Any,
    binding: Mapping[str, Any],
    paths: _RehearsalPaths,
    state: _RehearsalState,
    record: Mapping[str, Any],
    terminal: set[str],
    *,
    expected_worker: str,
    expected_attempt: str,
    write_private: Callable[..., Any],
    digest: Callable[[Any], str],
    contract_error: type[Exception],
) -> None:
    if state.keep_subscription:
        try:
            write_private(paths.cancel, {"status": "intent", "task_id": task_id, **binding})
        except FileExistsError:
            if _read_bound_receipt(paths.cancel, binding, contract_error)["task_id"] != task_id:
                raise contract_error("cancel identity mismatch")
        else:
            _check_rehearsal_record(
                client.cancel(task_id), task_id, task, binding, paths.claimed,
                expected_worker=expected_worker, expected_attempt=expected_attempt,
                write_private=write_private, digest=digest, contract_error=contract_error,
            )
        record = _check_rehearsal_record(
            client.get(task_id), task_id, task, binding, paths.claimed,
            expected_worker=expected_worker, expected_attempt=expected_attempt,
            write_private=write_private, digest=digest, contract_error=contract_error,
        )
        state.result.update({key: record[key] for key in ("worker", "attempt", "revision")})
        state.keep_subscription = record["status"] not in terminal
    if record["status"] == "cancelled":
        state.result["status"], state.result["reason"] = "cancelled", "cancellation_confirmed"


def _reconcile_submitted_rehearsal(
    client: Any,
    task: Any,
    binding: Mapping[str, Any],
    paths: _RehearsalPaths,
    state: _RehearsalState,
    *,
    deadline: datetime,
    cancel: bool,
    end: bool,
    expected_worker: str,
    expected_attempt: str,
    write_private: Callable[..., Any],
    digest: Callable[[Any], str],
    verify: Callable[..., dict[str, Any]],
    contract_error: type[Exception],
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    # Do not replace submit uncertainty until this whole sidecar is usable.
    task_id = _read_bound_receipt(paths.submitted, binding, contract_error)["task_id"]
    if not _is_nonempty_str(task_id):
        raise contract_error("task identity required")
    if state.expires is None:
        raise contract_error("subscription expiry required")
    now = (now_fn or (lambda: datetime.now(timezone.utc)))()
    cancelling = (cancel or end or paths.cancel.exists()
                  or now >= min(deadline, state.expires))
    state.result = {
        "status": "deferred" if cancelling else "unavailable",
        "reason": "cancellation_unconfirmed" if cancelling else "synthetic_readback_rejected",
        "task_id": task_id,
        **binding,
    }
    record = _check_rehearsal_record(
        client.get(task_id), task_id, task, binding, paths.claimed,
        expected_worker=expected_worker, expected_attempt=expected_attempt,
        write_private=write_private, digest=digest, contract_error=contract_error,
    )
    state.result.update({key: record[key] for key in ("worker", "attempt", "revision")})
    terminal = {"completed", "failed", "invalid_output", "cancelled"}
    state.keep_subscription = record["status"] not in terminal
    if cancelling:
        _cancel_submitted_rehearsal(
            client, task_id, task, binding, paths, state, record, terminal,
            expected_worker=expected_worker, expected_attempt=expected_attempt,
            write_private=write_private, digest=digest, contract_error=contract_error,
        )
    elif state.keep_subscription:
        state.result.update(
            status="deferred",
            reason=("ai_outcome_unknown" if record["status"] == "outcome_unknown" else "ai_task_pending"),
        )
    else:
        state.verified = {
            **binding,
            **verify(task, record, task_id=task_id, provider="dot"),
            "worker": record["worker"],
        }


def _cleanup_rehearsal_subscription(
    event_client: Any,
    state: _RehearsalState,
    *,
    end: bool,
    contract_error: type[Exception],
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    try:
        sub_state = _rehearsal_subscription(event_client, state.subscription_id, "get_event_subscription")
        now = (now_fn or (lambda: datetime.now(timezone.utc)))()
        retain = (state.keep_subscription and not end and state.expires is not None
                  and now < state.expires)
        if retain and sub_state["status"] == "active":
            if state.creation is None:
                raise contract_error("subscription creation evidence missing")
            _check_rehearsal_subscription(sub_state, state.creation, contract_error)
            state.result["cleanup"] = "retained"
            return
        if sub_state["status"] != "gone":
            _rehearsal_subscription(event_client, state.subscription_id, "delete_event_subscription")
        sub_state = _rehearsal_subscription(event_client, state.subscription_id, "get_event_subscription")
        if sub_state["status"] != "gone":
            raise contract_error("subscription cleanup is unconfirmed")
        state.result["cleanup"] = "gone"
        if retain:
            state.result["subscription_status"] = "gone"
    except Exception:
        state.verified = None
        state.result.update(cleanup="unknown", cleanup_reason="subscription_cleanup_unconfirmed")
        if state.result.get("reason") != "submit_outcome_unknown":
            state.result.update(status="unavailable", reason="subscription_cleanup_unconfirmed")


def _finalize_rehearsal_result(
    paths: _RehearsalPaths | None,
    state: _RehearsalState,
    binding: Mapping[str, Any] | None,
    *,
    write_private: Callable[..., Any],
    contract_error: type[Exception],
) -> dict[str, Any]:
    if state.verified is None or paths is None or binding is None:
        return state.result
    state.verified["cleanup"] = "gone"
    try:
        try:
            write_private(paths.verified, state.verified)
        except FileExistsError:
            if _read_bound_receipt(paths.verified, binding, contract_error) != state.verified:
                raise contract_error("verified receipt mismatch")
        return state.verified
    except Exception:
        return {**state.result, "status": "unavailable", "reason": "verified_receipt_unavailable"}


def run_historical_diagnosis_rehearsal(
    *, instance=None, occurrence=None, submitted_at=None, receipt_path=None,
    client=None, event_client=None, subscription_id=None, cancel=False,
    expected_worker=None, expected_attempt=None, subscription_creation=None, end=False,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Q04's fixed synthetic caller; clients and offline creation evidence are explicit.

    Pending work retains the same subscription across caller invocations. Dot
    claims/reports by callback; the caller never polls workers or subscribes.
    Explicit end or subscription expiry closes without claiming cancellation.
    """
    if any(value is None for value in (
        instance, occurrence, submitted_at, receipt_path, client, event_client,
        subscription_creation,
    )) or any(not _is_nonempty_str(value) for value in (
        subscription_id, expected_worker, expected_attempt,
    )):
        return {"status": "deferred", "reason": "explicit_synthetic_context_required"}

    from ai_service.scenarios import ContractError, load_instance
    from ai_service.scenarios.pilot import digest, prepare, submit, verify
    from ai_service.scenarios.pilot_cli import write_private

    clock = now_fn or (lambda: datetime.now(timezone.utc))
    state = _RehearsalState(
        subscription_id=subscription_id,
        result={"status": "unavailable", "reason": "synthetic_operation_rejected"},
    )
    paths: _RehearsalPaths | None = None
    binding: dict[str, Any] | None = None
    try:
        task, creation, binding, deadline, expires, paths = _prepare_rehearsal_context(
            instance=instance, occurrence=occurrence, submitted_at=submitted_at,
            receipt_path=receipt_path, subscription_id=subscription_id,
            expected_worker=expected_worker, expected_attempt=expected_attempt,
            subscription_creation=subscription_creation, load_instance=load_instance,
            prepare=prepare, digest=digest, contract_error=ContractError,
        )
        state.creation = creation
        state.expires = expires
        fresh = _resolve_rehearsal_binding(
            paths, binding, state, write_private=write_private, digest=digest,
            contract_error=ContractError,
        )
        sub_state = _rehearsal_subscription(event_client, state.subscription_id, "get_event_subscription")
        if state.creation is None:
            raise ContractError("subscription creation evidence missing")
        _check_rehearsal_subscription(sub_state, state.creation, ContractError)
        if fresh:
            _submit_rehearsal_task(
                client, task, binding, paths, state, sub_state,
                deadline=deadline, cancel=cancel, end=end,
                expected_worker=expected_worker, expected_attempt=expected_attempt,
                write_private=write_private, digest=digest, submit=submit,
                contract_error=ContractError, now_fn=clock,
            )
        if paths.submitted.exists():
            _reconcile_submitted_rehearsal(
                client, task, binding, paths, state,
                deadline=deadline, cancel=cancel, end=end,
                expected_worker=expected_worker, expected_attempt=expected_attempt,
                write_private=write_private, digest=digest, verify=verify,
                contract_error=ContractError, now_fn=clock,
            )
    except Exception:
        # Preserve uncertainty and its original binding; never echo transport errors.
        pass
    finally:
        _cleanup_rehearsal_subscription(
            event_client, state, end=end, contract_error=ContractError, now_fn=clock,
        )
    return _finalize_rehearsal_result(
        paths, state, binding, write_private=write_private, contract_error=ContractError,
    )
