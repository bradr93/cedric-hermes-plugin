"""The device store on its own (no Hermes)."""
from __future__ import annotations

import sqlite3
import stat

import pytest

from conftest import plugin_module

store_mod = plugin_module("store")
DeviceStore, WrongCode = store_mod.DeviceStore, store_mod.WrongCode


class Clock:
    def __init__(self, now=1_765_000_000):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return DeviceStore(tmp_path / "plugin-data" / "cedric", clock=clock)


def test_codes_are_eight_readable_characters(store):
    code = store.create_code()
    assert len(code.code) == 8 and set(code.code) <= set(store_mod.CODE_ALPHABET)
    assert code.display == f"{code.code[:4]}-{code.code[4:]}"


def test_only_hashes_are_stored(store):
    code = store.create_code()
    grant = store.redeem(code.code)
    dump = "\n".join(sqlite3.connect(store.path).iterdump())
    for secret in (code.code, grant.access_token, grant.refresh_token):
        assert secret not in dump


def test_secret_files_are_private(store):
    store.create_code()
    for path in (store.path, store.folder / "pepper"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_code_works_once(store):
    code = store.create_code(name="Brad's iPhone")
    grant = store.redeem(code.code)
    assert grant.device.name == "Brad's iPhone"
    with pytest.raises(WrongCode):
        store.redeem(code.code)


def test_the_phone_name_wins_over_the_cli_name(store):
    code = store.create_code(name="from the CLI")
    assert store.redeem(code.code, device_name="  Brad's\niPhone 17 ").device.name == "Brad's iPhone 17"


def test_typed_codes_forgive_case_dashes_and_look_alikes(store):
    code = store.create_code()
    typed = code.display.lower().replace("0", "o").replace("1", "l")
    assert store.redeem(typed).device.active


def test_a_code_runs_out_after_five_minutes(store, clock):
    code = store.create_code()
    assert store.has_waiting_code()
    clock.now += store_mod.CODE_TTL_SECONDS
    assert not store.has_waiting_code()
    with pytest.raises(WrongCode):
        store.redeem(code.code)


def test_too_many_wrong_codes_burn_the_waiting_ones(store):
    code = store.create_code()
    for _ in range(store_mod.MAX_WRONG_CODES):
        with pytest.raises(WrongCode):
            store.redeem("00000000")
    assert not store.has_waiting_code()
    with pytest.raises(WrongCode):
        store.redeem(code.code)


def test_access_tokens_expire_and_refresh_rotates(store, clock):
    grant = store.redeem(store.create_code().code)
    assert store.verify_access(grant.access_token)[0].id == grant.device.id
    clock.now += store_mod.ACCESS_TTL_SECONDS
    assert store.verify_access(grant.access_token) is None
    fresh = store.refresh(grant.refresh_token)
    assert fresh and fresh.access_token != grant.access_token
    assert store.refresh(grant.refresh_token) is None
    assert store.verify_access(fresh.access_token) is not None


def test_revoking_ends_both_tokens(store):
    grant = store.redeem(store.create_code().code)
    assert store.revoke(grant.device.id)
    assert store.verify_access(grant.access_token) is None
    assert store.refresh(grant.refresh_token) is None
    assert store.devices() == []
    assert store.devices(include_revoked=True)[0].revoked_at is not None
    assert not store.revoke(grant.device.id)


def test_other_tokens_never_reach_the_database(store):
    assert store.verify_access("eyJ.not-ours") is None
    assert store.refresh("not-ours") is None
    assert not store.revoke_by_refresh("not-ours")


def test_find_by_id_prefix_or_name(store):
    a = store.redeem(store.create_code().code, device_name="Kitchen iPad").device
    store.redeem(store.create_code().code, device_name="Brad's iPhone")
    assert store.find(a.id) == [a]
    assert store.find(a.id[:8]) == [a]
    assert store.find("kitchen ipad") == [a]
    assert store.find("dev") == []  # too short to be a prefix


def test_a_second_process_sees_the_same_codes(tmp_path, clock):
    folder = tmp_path / "cedric"
    cli, gateway = DeviceStore(folder, clock=clock), DeviceStore(folder, clock=clock)
    code = cli.create_code()
    assert gateway.has_waiting_code()
    assert gateway.redeem(code.code).device in cli.devices()
