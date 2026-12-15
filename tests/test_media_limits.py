"""Offline checks for the calibrated media-child resource limits (G2/T0.4)."""

from __future__ import annotations

from vidnote.worker_media import DEFAULT_ADDRESS_SPACE_MIB, _address_space_limit

GIB = 1024 ** 3
MIB = 1024 ** 2


def test_default_address_space_matches_container_calibration(monkeypatch) -> None:
    monkeypatch.delenv("VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB", raising=False)
    assert DEFAULT_ADDRESS_SPACE_MIB == 12 * 1024
    assert _address_space_limit() == 12 * GIB


def test_address_space_env_override_and_floor(monkeypatch) -> None:
    monkeypatch.setenv("VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB", "8192")
    assert _address_space_limit() == 8 * GIB
    # Too-small values are clamped so a typo cannot make every job fail.
    monkeypatch.setenv("VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB", "1")
    assert _address_space_limit() == 1024 * MIB


def test_invalid_address_space_falls_back_to_default(monkeypatch) -> None:
    monkeypatch.setenv("VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB", "many")
    assert _address_space_limit() == 12 * GIB
