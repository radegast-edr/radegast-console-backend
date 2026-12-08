import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select

import app.services.quotas as quota_service
from app.config import Settings, settings
from app.middleware.session import create_session_cookie
from app.models.associations import device_group_devices, team_device_groups, team_users
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.exclusion import Exclusion
from app.models.log import Log, LogSeen
from app.models.team import PermissionAdmin, Team
from app.models.user import User, UserRole


def test_quota_settings_defaults_and_env(monkeypatch):
    default_settings = Settings()
    assert default_settings.default_user_quota_mb is None
    assert default_settings.default_group_quota_mb is None
    assert default_settings.default_device_quota_mb is None
    assert default_settings.enable_quota_enforcement_worker is True
    assert default_settings.quota_enforcement_interval_minutes == 15

    monkeypatch.setenv("RADEGAST_DEFAULT_USER_QUOTA_MB", "500")
    monkeypatch.setenv("RADEGAST_DEFAULT_GROUP_QUOTA_MB", "250")
    monkeypatch.setenv("RADEGAST_DEFAULT_DEVICE_QUOTA_MB", "50")
    monkeypatch.setenv("RADEGAST_ENABLE_QUOTA_ENFORCEMENT_WORKER", "false")
    monkeypatch.setenv("RADEGAST_QUOTA_ENFORCEMENT_INTERVAL_MINUTES", "30")

    overridden = Settings()
    assert overridden.default_user_quota_mb == 500
    assert overridden.default_group_quota_mb == 250
    assert overridden.default_device_quota_mb == 50
    assert overridden.enable_quota_enforcement_worker is False
    assert overridden.quota_enforcement_interval_minutes == 30


def test_quota_resolution_rules(monkeypatch):
    mb = 1024 * 1024
    monkeypatch.setattr(settings, "default_user_quota_mb", 100)
    monkeypatch.setattr(settings, "default_group_quota_mb", 200)
    monkeypatch.setattr(settings, "default_device_quota_mb", 50)

    # User: None -> env default, -1 -> unlimited (None), >= 0 -> DB override
    u_default = User(email="a@x.com", password="h", role=UserRole.user, quota_bytes=None)
    u_unlimited = User(email="b@x.com", password="h", role=UserRole.user, quota_bytes=-1)
    u_custom = User(email="c@x.com", password="h", role=UserRole.user, quota_bytes=12345)
    assert quota_service.resolve_user_quota_bytes(u_default) == 100 * mb
    assert quota_service.resolve_user_quota_bytes(u_unlimited) is None
    assert quota_service.resolve_user_quota_bytes(u_custom) == 12345

    # Group overall & per-device
    g_default = DeviceGroup(name="g1", quota_bytes=None, device_quota_bytes=None)
    g_unlimited = DeviceGroup(name="g2", quota_bytes=-1, device_quota_bytes=-1)
    g_custom = DeviceGroup(name="g3", quota_bytes=300 * mb, device_quota_bytes=10 * mb)
    assert quota_service.resolve_group_quota_bytes(g_default) == 200 * mb
    assert quota_service.resolve_group_quota_bytes(g_unlimited) is None
    assert quota_service.resolve_group_quota_bytes(g_custom) == 300 * mb

    # Device in multiple groups uses smallest finite per-device quota
    dev_multi = Device(name="d1", token="t1")
    dev_multi.groups = [g_default, g_unlimited, g_custom]
    assert quota_service.resolve_device_quota_bytes(dev_multi) == 10 * mb

    # Device in only unlimited groups -> unlimited (None)
    dev_unlim = Device(name="d2", token="t2")
    dev_unlim.groups = [g_unlimited]
    assert quota_service.resolve_device_quota_bytes(dev_unlim) is None

    # Device with no groups -> env default
    dev_orphan = Device(name="d3", token="t3")
    dev_orphan.groups = []
    assert quota_service.resolve_device_quota_bytes(dev_orphan) == 50 * mb


@pytest.mark.asyncio
async def test_admin_update_user_quota_api(admin_client: AsyncClient, db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_user_quota_mb", 10)
    target_user = User(email="target@example.com", password="h", role=UserRole.user, verified=True)
    db_session.add(target_user)
    await db_session.commit()
    await db_session.refresh(target_user)

    user_client = AsyncClient(transport=admin_client._transport, base_url="http://test")
    user_client.cookies.set(settings.session_cookie_name, create_session_cookie("user", target_user.id))

    # Non-admin cannot update user quota
    forbidden = await user_client.patch(f"/api/v1/admin/users/{target_user.id}/quota", json={"quota_bytes": 5000})
    assert forbidden.status_code == 403

    # Invalid value (< -1) rejected
    invalid = await admin_client.patch(f"/api/v1/admin/users/{target_user.id}/quota", json={"quota_bytes": -2})
    assert invalid.status_code == 422

    # Non-existent user -> 404
    missing = await admin_client.patch("/api/v1/admin/users/999999/quota", json={"quota_bytes": 5000})
    assert missing.status_code == 404

    # Default state before override
    me_before = await user_client.get("/api/v1/user/me")
    assert me_before.status_code == 200
    assert me_before.json()["quota_bytes"] is None
    assert me_before.json()["effective_quota_bytes"] == 10 * 1024 * 1024
    assert me_before.json()["default_quota_bytes"] == 10 * 1024 * 1024

    # Set custom override
    resp = await admin_client.patch(f"/api/v1/admin/users/{target_user.id}/quota", json={"quota_bytes": 4096})
    assert resp.status_code == 200
    assert resp.json()["quota_bytes"] == 4096
    assert resp.json()["effective_quota_bytes"] == 4096
    assert resp.json()["default_quota_bytes"] == 10 * 1024 * 1024

    me_custom = await user_client.get("/api/v1/user/me")
    assert me_custom.json()["quota_bytes"] == 4096
    assert me_custom.json()["effective_quota_bytes"] == 4096

    # Set explicit unlimited (-1)
    resp_unlim = await admin_client.patch(f"/api/v1/admin/users/{target_user.id}/quota", json={"quota_bytes": -1})
    assert resp_unlim.status_code == 200
    assert resp_unlim.json()["quota_bytes"] == -1
    assert resp_unlim.json()["effective_quota_bytes"] is None

    # Reset to server default (null)
    resp_reset = await admin_client.patch(f"/api/v1/admin/users/{target_user.id}/quota", json={"quota_bytes": None})
    assert resp_reset.status_code == 200
    assert resp_reset.json()["quota_bytes"] is None
    assert resp_reset.json()["effective_quota_bytes"] == 10 * 1024 * 1024

    # /admin/users and /admin/devices list endpoints include quota fields
    users_list = await admin_client.get("/api/v1/admin/users")
    assert users_list.status_code == 200
    listed = next(u for u in users_list.json() if u["id"] == target_user.id)
    assert listed["effective_quota_bytes"] == 10 * 1024 * 1024

    await user_client.aclose()


@pytest.mark.asyncio
async def test_group_quota_api_permissions_and_multi_group_device(auth_client: AsyncClient, client: AsyncClient, db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_group_quota_mb", None)
    monkeypatch.setattr(settings, "default_device_quota_mb", None)

    res = await db_session.execute(select(User).where(User.email == "test@example.com"))
    owner = res.scalar_one()

    # Create a second user without admin permissions on the group
    other_user = User(email="readonly@example.com", password="h", role=UserRole.user, verified=True)
    db_session.add(other_user)
    await db_session.flush()

    root_team = Team(name="Root", permission_admin=PermissionAdmin.write, managing_team_id=None)
    db_session.add(root_team)
    await db_session.flush()

    child_team = Team(name="Child", permission_admin=None, managing_team_id=root_team.id)
    db_session.add(child_team)
    await db_session.flush()

    grp_a = DeviceGroup(name="Group A")
    grp_b = DeviceGroup(name="Group B")
    dev = Device(name="Shared Dev", token="tok-shared", total_space_used=128)
    db_session.add_all([grp_a, grp_b, dev])
    await db_session.flush()

    await db_session.execute(
        team_users.insert(),
        [
            {"team_id": root_team.id, "user_id": owner.id},
            {"team_id": child_team.id, "user_id": other_user.id},
        ],
    )
    await db_session.execute(
        team_device_groups.insert(),
        [
            {"team_id": child_team.id, "device_group_id": grp_a.id},
            {"team_id": root_team.id, "device_group_id": grp_b.id},
        ],
    )
    await db_session.execute(
        device_group_devices.insert(),
        [
            {"device_group_id": grp_a.id, "device_id": dev.id},
            {"device_group_id": grp_b.id, "device_id": dev.id},
        ],
    )
    await db_session.commit()

    # Owner manages grp_a transitively via root_team -> child_team
    resp_a = await auth_client.patch(
        f"/api/v1/groups/{grp_a.id}/quota",
        json={"quota_bytes": 5000, "device_quota_bytes": 2000},
    )
    assert resp_a.status_code == 200
    assert resp_a.json()["quota_bytes"] == 5000
    assert resp_a.json()["effective_quota_bytes"] == 5000
    assert resp_a.json()["device_quota_bytes"] == 2000
    assert resp_a.json()["effective_device_quota_bytes"] == 2000

    # Partial update on grp_b sets smaller per-device quota (1000)
    resp_b = await auth_client.patch(
        f"/api/v1/groups/{grp_b.id}/quota",
        json={"device_quota_bytes": 1000},
    )
    assert resp_b.status_code == 200
    assert resp_b.json()["quota_bytes"] is None
    assert resp_b.json()["effective_device_quota_bytes"] == 1000

    # Device endpoints reflect smallest quota (1000)
    dev_detail = await auth_client.get(f"/api/v1/devices/{dev.id}")
    assert dev_detail.status_code == 200
    assert dev_detail.json()["effective_quota_bytes"] == 1000

    dev_list = await auth_client.get("/api/v1/devices/")
    assert any(d["id"] == dev.id and d["effective_quota_bytes"] == 1000 for d in dev_list.json())

    grp_detail = await auth_client.get(f"/api/v1/groups/{grp_a.id}")
    assert grp_detail.json()["quota_bytes"] == 5000
    assert grp_detail.json()["devices"][0]["effective_quota_bytes"] == 1000

    dash = await auth_client.get("/api/v1/dashboard/")
    assert any(d["id"] == dev.id and d["effective_quota_bytes"] == 1000 for d in dash.json()["devices"])
    assert any(g["id"] == grp_a.id and g["effective_quota_bytes"] == 5000 for g in dash.json()["groups"])

    # Invalid quota rejected
    bad = await auth_client.patch(f"/api/v1/groups/{grp_a.id}/quota", json={"quota_bytes": -5})
    assert bad.status_code == 422

    # Non-admin member cannot update group quota
    cookie = create_session_cookie("user", other_user.id)
    client.cookies.set(settings.session_cookie_name, cookie)
    denied = await client.patch(f"/api/v1/groups/{grp_a.id}/quota", json={"quota_bytes": 9999})
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_enforce_device_quota_deletes_oldest_logs(db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_device_quota_mb", None)
    monkeypatch.setattr(settings, "default_group_quota_mb", None)
    monkeypatch.setattr(settings, "default_user_quota_mb", None)

    user = User(email="u@x.com", password="h", role=UserRole.user, verified=True)
    grp_big = DeviceGroup(name="Big", device_quota_bytes=1000)
    grp_small = DeviceGroup(name="Small", device_quota_bytes=250)
    dev = Device(name="Dev", token="tok", total_space_used=400)
    db_session.add_all([user, grp_big, grp_small, dev])
    await db_session.flush()

    await db_session.execute(
        device_group_devices.insert(),
        [
            {"device_group_id": grp_big.id, "device_id": dev.id},
            {"device_group_id": grp_small.id, "device_id": dev.id},
        ],
    )

    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    l1 = Log(device_id=dev.id, time=t0, content="a" * 100, bytes_used=100)
    l2 = Log(device_id=dev.id, time=t0 + timedelta(minutes=1), content="b" * 100, bytes_used=100)
    l3 = Log(device_id=dev.id, time=t0 + timedelta(minutes=2), content="c" * 100, bytes_used=100)
    l4 = Log(device_id=dev.id, time=t0 + timedelta(minutes=3), content="d" * 100, bytes_used=100)
    db_session.add_all([l1, l2, l3, l4])
    await db_session.flush()

    # Add LogSeen and Exclusion referencing oldest log l1 to verify FK cleanup
    db_session.add(LogSeen(user_id=user.id, log_id=l1.id))
    excl = Exclusion(
        device_group_id=grp_small.id,
        name="excl",
        jsonata_query="true",
        alert_id=l1.id,
        exclusion_type="hard",
    )
    db_session.add(excl)
    await db_session.commit()

    # Smallest quota is 250 bytes -> excess is 150 bytes -> l1 (100) + l2 (100) deleted (200 freed -> 200 <= 250)
    await quota_service.enforce_all_quotas(db_session)

    remaining_logs = (await db_session.execute(select(Log).order_by(Log.time.asc()))).scalars().all()
    assert [log.id for log in remaining_logs] == [l3.id, l4.id]

    refreshed_dev = (await db_session.execute(select(Device).where(Device.id == dev.id))).scalar_one()
    assert refreshed_dev.total_space_used == 200

    refreshed_excl = (await db_session.execute(select(Exclusion).where(Exclusion.id == excl.id))).scalar_one()
    assert refreshed_excl.alert_id is None


@pytest.mark.asyncio
async def test_enforce_group_and_user_quotas_globally_oldest(db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_device_quota_mb", None)
    monkeypatch.setattr(settings, "default_group_quota_mb", None)
    monkeypatch.setattr(settings, "default_user_quota_mb", None)

    root_admin = User(email="root@x.com", password="h", role=UserRole.user, verified=True, quota_bytes=250)
    managed_only = User(email="sub@x.com", password="h", role=UserRole.user, verified=True, quota_bytes=50)
    db_session.add_all([root_admin, managed_only])
    await db_session.flush()

    root_team = Team(name="Root", permission_admin=PermissionAdmin.write, managing_team_id=None)
    db_session.add(root_team)
    await db_session.flush()

    child_team = Team(name="Child", permission_admin=PermissionAdmin.write, managing_team_id=root_team.id)
    db_session.add(child_team)
    await db_session.flush()

    grp_1 = DeviceGroup(name="G1", quota_bytes=350)  # overall quota 350
    grp_2 = DeviceGroup(name="G2", quota_bytes=None)
    dev_1 = Device(name="D1", token="t1", total_space_used=200)
    dev_2 = Device(name="D2", token="t2", total_space_used=200)
    dev_3 = Device(name="D3", token="t3", total_space_used=100)
    db_session.add_all([grp_1, grp_2, dev_1, dev_2, dev_3])
    await db_session.flush()

    await db_session.execute(
        team_users.insert(),
        [
            {"team_id": root_team.id, "user_id": root_admin.id},
            {"team_id": child_team.id, "user_id": managed_only.id},
        ],
    )
    await db_session.execute(
        team_device_groups.insert(),
        [
            {"team_id": root_team.id, "device_group_id": grp_1.id},
            {"team_id": child_team.id, "device_group_id": grp_2.id},
        ],
    )
    await db_session.execute(
        device_group_devices.insert(),
        [
            {"device_group_id": grp_1.id, "device_id": dev_1.id},
            {"device_group_id": grp_1.id, "device_id": dev_2.id},
            {"device_group_id": grp_2.id, "device_id": dev_3.id},
        ],
    )

    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    # Chronological order across dev_1, dev_2, dev_3:
    # t+0: dev_2 (100)
    # t+1: dev_3 (100)
    # t+2: dev_1 (100)
    # t+3: dev_1 (100)
    # t+4: dev_2 (100)
    l_oldest_d2 = Log(device_id=dev_2.id, time=t0, content="x" * 100, bytes_used=100)
    l_d3 = Log(device_id=dev_3.id, time=t0 + timedelta(minutes=1), content="x" * 100, bytes_used=100)
    l_d1_a = Log(device_id=dev_1.id, time=t0 + timedelta(minutes=2), content="x" * 100, bytes_used=100)
    l_d1_b = Log(device_id=dev_1.id, time=t0 + timedelta(minutes=3), content="x" * 100, bytes_used=100)
    l_newest_d2 = Log(device_id=dev_2.id, time=t0 + timedelta(minutes=4), content="x" * 100, bytes_used=100)
    db_session.add_all([l_oldest_d2, l_d3, l_d1_a, l_d1_b, l_newest_d2])
    await db_session.commit()

    await quota_service.enforce_all_quotas(db_session)

    # First, grp_1 (400 > 350) deletes l_oldest_d2 (100 bytes), bringing grp_1 to 300 and total user usage to 400.
    # Then, root_admin (400 > 250) deletes globally oldest remaining logs across dev_1/dev_2/dev_3:
    # deletes l_d3 (100 -> 300) and l_d1_a (100 -> 200 <= 250).
    # managed_only is NOT in a qualifying root team so does NOT trigger further deletion.
    remaining = (await db_session.execute(select(Log).order_by(Log.time.asc()))).scalars().all()
    assert [log.id for log in remaining] == [l_d1_b.id, l_newest_d2.id]

    refreshed_root = (await db_session.execute(select(User).where(User.id == root_admin.id))).scalar_one()
    refreshed_sub = (await db_session.execute(select(User).where(User.id == managed_only.id))).scalar_one()
    refreshed_g1 = (await db_session.execute(select(DeviceGroup).where(DeviceGroup.id == grp_1.id))).scalar_one()
    assert refreshed_root.total_space_used == 200
    assert refreshed_sub.total_space_used == 0
    assert refreshed_g1.total_space_used == 200


@pytest.mark.asyncio
async def test_process_quota_enforcement_loop_respects_lock(monkeypatch, tmp_path):
    lock_path = tmp_path / "radegast-quota-test.lock"
    monkeypatch.setattr(settings, "worker_lock_path", str(lock_path))

    first_started = asyncio.Event()
    second_started = asyncio.Event()
    continue_first = asyncio.Event()
    call_count = 0

    async def fake_enforce_all_quotas(session=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_started.set()
            await continue_first.wait()
        else:
            second_started.set()

    real_sleep = asyncio.sleep
    monkeypatch.setattr(quota_service, "enforce_all_quotas", fake_enforce_all_quotas)
    monkeypatch.setattr(quota_service.asyncio, "sleep", lambda s: real_sleep(0.01))

    task1 = asyncio.create_task(quota_service.process_quota_enforcement_loop())
    await asyncio.wait_for(first_started.wait(), timeout=2.0)

    task2 = asyncio.create_task(quota_service.process_quota_enforcement_loop())
    await asyncio.sleep(0.1)
    assert call_count == 1
    assert not second_started.is_set()

    continue_first.set()
    task1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task1

    await asyncio.wait_for(second_started.wait(), timeout=2.0)
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2


@pytest.mark.asyncio
async def test_enforce_quotas_handles_empty_or_out_of_sync_logs(db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_device_quota_mb", None)
    grp = DeviceGroup(name="SyncGrp", device_quota_bytes=50)
    dev = Device(name="SyncDev", token="tok-sync", total_space_used=500)
    db_session.add_all([grp, dev])
    await db_session.flush()
    await db_session.execute(device_group_devices.insert().values(device_group_id=grp.id, device_id=dev.id))
    # Only a single 0-byte log exists despite total_space_used=500
    db_session.add(Log(device_id=dev.id, time=datetime(2026, 1, 1, tzinfo=UTC), content="", bytes_used=0))
    await db_session.commit()

    await quota_service.enforce_all_quotas(db_session)

    remaining = (await db_session.execute(select(Log).where(Log.device_id == dev.id))).scalars().all()
    assert remaining == []


@pytest.mark.asyncio
async def test_enforce_all_quotas_without_session_commits_small_batches(db_session, monkeypatch, caplog):
    monkeypatch.setattr(settings, "default_device_quota_mb", None)
    monkeypatch.setattr(settings, "default_group_quota_mb", None)
    monkeypatch.setattr(settings, "default_user_quota_mb", None)

    assert quota_service.BATCH_SIZE == 50
    assert quota_service.MAX_BATCH_BYTES == 5 * 1024 * 1024

    grp = DeviceGroup(name="BatchGrp", device_quota_bytes=150)
    dev = Device(name="BatchDev", token="tok-batch", total_space_used=1200)
    db_session.add_all([grp, dev])
    await db_session.flush()
    await db_session.execute(device_group_devices.insert().values(device_group_id=grp.id, device_id=dev.id))

    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    logs = [
        Log(
            device_id=dev.id,
            time=t0 + timedelta(seconds=i),
            content="x" * 10,
            bytes_used=10,
        )
        for i in range(120)
    ]
    db_session.add_all(logs)
    await db_session.commit()
    dev_id = dev.id

    with caplog.at_level("INFO", logger="radegast.worker.quotas"):
        await quota_service.enforce_all_quotas()

    db_session.expire_all()
    remaining = (await db_session.execute(select(Log).where(Log.device_id == dev_id).order_by(Log.time.asc()))).scalars().all()
    assert len(remaining) == 15
    assert remaining[0].time.replace(tzinfo=UTC) == t0 + timedelta(seconds=105)

    refreshed_dev = (await db_session.execute(select(Device).where(Device.id == dev_id))).scalar_one()
    assert refreshed_dev.total_space_used == 150

    batch_logs = [r.getMessage() for r in caplog.records if "Deleted batch of" in r.getMessage()]
    assert len(batch_logs) == 3
    assert "Deleted batch of 50 log(s)" in batch_logs[0]
    assert "Deleted batch of 50 log(s)" in batch_logs[1]
    assert "Deleted batch of 5 log(s)" in batch_logs[2]


@pytest.mark.asyncio
async def test_enforce_all_quotas_respects_max_batch_bytes_and_multi_device_order(db_session, monkeypatch, caplog):
    monkeypatch.setattr(settings, "default_device_quota_mb", None)
    monkeypatch.setattr(settings, "default_group_quota_mb", None)
    monkeypatch.setattr(settings, "default_user_quota_mb", None)
    monkeypatch.setattr(quota_service, "MAX_BATCH_BYTES", 250)

    grp = DeviceGroup(name="ByteCapGrp", quota_bytes=200)
    d1 = Device(name="D1", token="tok-d1", total_space_used=400)
    d2 = Device(name="D2", token="tok-d2", total_space_used=400)
    db_session.add_all([grp, d1, d2])
    await db_session.flush()
    await db_session.execute(
        device_group_devices.insert(),
        [
            {"device_group_id": grp.id, "device_id": d1.id},
            {"device_group_id": grp.id, "device_id": d2.id},
        ],
    )

    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    # 4 logs of 200 bytes each (800 total, quota 200 -> must delete 3 oldest in 3 separate 1-log batches due to 250B cap)
    l1 = Log(device_id=d2.id, time=t0, content="a", bytes_used=200)
    l2 = Log(device_id=d1.id, time=t0, content="b", bytes_used=200)  # tied timestamp, higher id
    l3 = Log(device_id=d1.id, time=t0 + timedelta(seconds=1), content="c", bytes_used=200)
    l4 = Log(device_id=d2.id, time=t0 + timedelta(seconds=2), content="d", bytes_used=200)
    db_session.add_all([l1, l2, l3, l4])
    await db_session.commit()
    l4_id = l4.id

    with caplog.at_level("INFO", logger="radegast.worker.quotas"):
        await quota_service.enforce_all_quotas()

    db_session.expire_all()
    remaining = (await db_session.execute(select(Log).order_by(Log.time.asc(), Log.id.asc()))).scalars().all()
    assert [log.id for log in remaining] == [l4_id]

    batch_logs = [r.getMessage() for r in caplog.records if "Deleted batch of" in r.getMessage()]
    assert len(batch_logs) == 3
    assert all("Deleted batch of 1 log(s)" in msg for msg in batch_logs)
