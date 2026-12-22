"""scripts/cleanup-orphan-batches.py の force_fail / 適用ループのテスト。

競合で status が先に更新された場合 (ConditionalCheckFailedException) に
1 件の失敗でループが止まらず、残りのアイテムが適用されることを検証する。
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "cleanup-orphan-batches.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("cleanup_orphan_batches", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cleanup = _load_script()
NOW = datetime(2026, 4, 28, 12, 0, 0, tzinfo=UTC)


def _create_table() -> Any:
    ddb = boto3.resource("dynamodb", region_name="ap-northeast-1")
    table = ddb.create_table(
        TableName="BatchTable",
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    table.wait_until_exists()
    return table


def _meta(batch_id: str, status: str) -> dict[str, Any]:
    return {
        "PK": f"BATCH#{batch_id}",
        "SK": "META",
        "batchJobId": batch_id,
        "status": status,
        "createdAt": "2026-04-01T00:00:00.000Z",
        "updatedAt": "2026-04-01T00:00:00.000Z",
        "GSI1PK": f"STATUS#{status}#202604",
    }


@mock_aws
def test_force_fail_transitions_processing_item() -> None:
    table = _create_table()
    table.put_item(Item=_meta("b-ok", "PROCESSING"))

    assert cleanup.force_fail(table, _meta("b-ok", "PROCESSING"), NOW) is True

    item = table.get_item(Key={"PK": "BATCH#b-ok", "SK": "META"})["Item"]
    assert item["status"] == "FAILED"
    assert item["GSI1PK"] == "STATUS#FAILED#202604"


@mock_aws
def test_force_fail_skips_when_status_changed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    table = _create_table()
    table.put_item(Item=_meta("b-race", "COMPLETED"))

    assert cleanup.force_fail(table, _meta("b-race", "PROCESSING"), NOW) is False

    item = table.get_item(Key={"PK": "BATCH#b-race", "SK": "META"})["Item"]
    assert item["status"] == "COMPLETED"
    assert "skipped (status changed): b-race" in capsys.readouterr().out


@mock_aws
def test_force_fail_reraises_other_client_errors() -> None:
    table = boto3.resource("dynamodb", region_name="ap-northeast-1").Table(
        "MissingTable"
    )

    with pytest.raises(ClientError) as exc_info:
        cleanup.force_fail(table, _meta("b-x", "PROCESSING"), NOW)

    assert exc_info.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_force_fail_main_loop_continues_after_race(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stale = _meta("b-stale", "PROCESSING")
    already_done = _meta("b-done", "PROCESSING")  # DDB 上は既に COMPLETED
    calls: list[str] = []

    class FakeTable:
        def update_item(self, **kwargs: Any) -> None:
            batch_id = kwargs["Key"]["PK"].removeprefix("BATCH#")
            calls.append(batch_id)
            if batch_id == "b-done":
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}},
                    "UpdateItem",
                )

    class FakeDdb:
        def Table(self, name: str) -> FakeTable:
            return FakeTable()

    monkeypatch.setattr(cleanup.boto3, "resource", lambda *a, **k: FakeDdb())
    monkeypatch.setattr(
        cleanup, "scan_meta_items", lambda table: iter([already_done, stale])
    )
    monkeypatch.setattr(
        cleanup,
        "classify",
        lambda item, stale_sec, now: (["stale PROCESSING"], "force-fail"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["cleanup-orphan-batches.py", "--table", "BatchTable", "--force-fail"],
    )

    assert cleanup.main() == 0

    out = capsys.readouterr().out
    assert calls == ["b-done", "b-stale"]
    assert "skipped (status changed): b-done" in out
    assert "force-fail applied: 1" in out


def test_main_loop_continues_after_unexpected_item_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    items = [_meta("b-boom", "PROCESSING"), _meta("b-next", "PROCESSING")]
    applied: list[str] = []

    class FakeTable:
        def update_item(self, **kwargs: Any) -> None:
            batch_id = kwargs["Key"]["PK"].removeprefix("BATCH#")
            if batch_id == "b-boom":
                raise RuntimeError("throttled")
            applied.append(batch_id)

    class FakeDdb:
        def Table(self, name: str) -> FakeTable:
            return FakeTable()

    monkeypatch.setattr(cleanup.boto3, "resource", lambda *a, **k: FakeDdb())
    monkeypatch.setattr(cleanup, "scan_meta_items", lambda table: iter(items))
    monkeypatch.setattr(
        cleanup,
        "classify",
        lambda item, stale_sec, now: (["stale PROCESSING"], "force-fail"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["cleanup-orphan-batches.py", "--table", "BatchTable", "--force-fail"],
    )

    assert cleanup.main() == 1

    out = capsys.readouterr().out
    assert applied == ["b-next"]
    assert "failed (batchJobId=b-boom): throttled" in out
    assert "force-fail applied: 1" in out
    assert "repair errors: 1" in out


def test_fix_gsi_main_returns_nonzero_when_repair_errors_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _meta("b-gsi", "PROCESSING")

    class FakeDdb:
        def Table(self, name: str) -> Any:
            return object()

    monkeypatch.setattr(cleanup.boto3, "resource", lambda *a, **k: FakeDdb())
    monkeypatch.setattr(cleanup, "scan_meta_items", lambda table: iter([item]))
    monkeypatch.setattr(
        cleanup,
        "classify",
        lambda item, stale_sec, now: (["GSI1PK drift"], "fix-gsi"),
    )
    monkeypatch.setattr(
        cleanup, "fix_gsi", lambda table, item: (_ for _ in ()).throw(
            ClientError({"Error": {"Code": "AccessDeniedException"}}, "UpdateItem")
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["cleanup-orphan-batches.py", "--table", "BatchTable", "--fix-gsi"],
    )

    assert cleanup.main() == 1


def test_fix_failed_totals_main_returns_nonzero_when_repair_errors_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _meta("b-totals", "FAILED")

    class FakeTable:
        def update_item(self, **kwargs: Any) -> None:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException"}}, "UpdateItem"
            )

    class FakeDdb:
        def Table(self, name: str) -> FakeTable:
            return FakeTable()

    monkeypatch.setattr(cleanup.boto3, "resource", lambda *a, **k: FakeDdb())
    monkeypatch.setattr(cleanup, "scan_meta_items", lambda table: iter([item]))
    monkeypatch.setattr(
        cleanup,
        "classify",
        lambda item, stale_sec, now: (["FAILED totals mismatch"], "fix-failed-totals"),
    )
    monkeypatch.setattr(
        cleanup,
        "fix_failed_totals",
        lambda table, item: table.update_item(),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cleanup-orphan-batches.py",
            "--table",
            "BatchTable",
            "--fix-failed-totals",
        ],
    )

    assert cleanup.main() == 1
