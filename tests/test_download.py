"""Tests for the gphotos_export.download module."""

from unittest.mock import MagicMock, patch

import pytest
from selenium.common.exceptions import InvalidSessionIdException

from gphotos_export.download import _navigate, download_single


class TestInvalidSessionHandling:
    def test_download_single_propagates_invalid_session(self, tmp_path):
        staging = tmp_path / "staging"
        staging.mkdir()
        downloads = tmp_path / "downloads"
        downloads.mkdir()

        driver = MagicMock()
        error = InvalidSessionIdException("invalid session id")

        with patch(
            "gphotos_export.download.trigger_download",
            side_effect=error,
        ):
            with pytest.raises(InvalidSessionIdException):
                download_single(driver, staging, downloads)

    def test_navigate_propagates_invalid_session(self):
        driver = MagicMock()
        driver.execute_script.side_effect = InvalidSessionIdException(
            "invalid session id"
        )

        with pytest.raises(InvalidSessionIdException):
            _navigate(driver, "https://photos.google.com/photo/abc", "forward")

class TestRestartDriver:
    def test_restarts_with_same_profile_and_reopens_photo(self, tmp_path):
        from gphotos_export.download import _restart_driver

        old_driver = MagicMock()
        new_driver = MagicMock()
        session_dir = tmp_path / "session"
        staging_dir = tmp_path / "staging"
        resume_url = "https://photos.google.com/photo/abc"

        with patch(
            "gphotos_export.download.create_driver",
            return_value=new_driver,
        ) as create:
            result = _restart_driver(
                old_driver,
                headed=False,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=resume_url,
            )

        old_driver.quit.assert_called_once()
        create.assert_called_once_with(
            headed=False,
            user_data_dir=session_dir,
            download_dir=staging_dir,
        )
        new_driver.get.assert_called_once_with(resume_url)
        assert result is new_driver

    def test_quits_replacement_driver_if_reopening_photo_fails(self, tmp_path):
        from gphotos_export.download import _restart_driver

        old_driver = MagicMock()
        new_driver = MagicMock()
        new_driver.get.side_effect = RuntimeError("navigation failed")

        with patch(
            "gphotos_export.download.create_driver",
            return_value=new_driver,
        ):
            with pytest.raises(RuntimeError, match="navigation failed"):
                _restart_driver(
                    old_driver,
                    headed=False,
                    session_dir=tmp_path / "session",
                    staging_dir=tmp_path / "staging",
                    resume_url="https://photos.google.com/photo/abc",
                )

        old_driver.quit.assert_called_once()
        new_driver.quit.assert_called_once()

    def test_recovery_stops_after_max_attempts(self, tmp_path):
        from gphotos_export.download import (
            _recover_driver,
            MAX_SESSION_RECOVERY_ATTEMPTS,
        )

        old_driver = MagicMock()

        with patch(
            "gphotos_export.download._restart_driver",
            side_effect=RuntimeError("Chrome failed to start"),
        ) as restart, patch("gphotos_export.download.time.sleep"):
            with pytest.raises(RuntimeError, match="Could not recover"):
                _recover_driver(
                    old_driver,
                    headed=False,
                    session_dir=tmp_path / "session",
                    staging_dir=tmp_path / "staging",
                    resume_url="https://photos.google.com/photo/abc",
                )

        assert restart.call_count == MAX_SESSION_RECOVERY_ATTEMPTS


class TestRunWithRecovery:
    def test_retries_interrupted_operation_with_replacement_driver(self, tmp_path):
        from unittest.mock import call

        from gphotos_export.download import _run_with_recovery

        old_driver = MagicMock()
        new_driver = MagicMock()
        session_dir = tmp_path / "session"
        staging_dir = tmp_path / "staging"
        resume_url = "https://photos.google.com/photo/abc"

        operation = MagicMock(
            side_effect=[
                InvalidSessionIdException("session died"),
                "success",
            ]
        )

        with patch(
            "gphotos_export.download._recover_driver",
            return_value=new_driver,
        ) as recover:
            result_driver, result = _run_with_recovery(
                old_driver,
                operation,
                headed=False,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=resume_url,
            )

        assert result_driver is new_driver
        assert result == "success"
        assert operation.call_args_list == [call(old_driver), call(new_driver)]
        recover.assert_called_once_with(
            old_driver,
            headed=False,
            session_dir=session_dir,
            staging_dir=staging_dir,
            resume_url=resume_url,
        )

    def test_stops_if_replacement_session_also_dies(self, tmp_path):
        from gphotos_export.download import _run_with_recovery

        old_driver = MagicMock()
        new_driver = MagicMock()

        operation = MagicMock(
            side_effect=InvalidSessionIdException("session died")
        )

        with patch(
            "gphotos_export.download._recover_driver",
            return_value=new_driver,
        ):
            with pytest.raises(RuntimeError, match="failed again after recovery"):
                _run_with_recovery(
                    old_driver,
                    operation,
                    headed=False,
                    session_dir=tmp_path / "session",
                    staging_dir=tmp_path / "staging",
                    resume_url="https://photos.google.com/photo/abc",
                )

        new_driver.quit.assert_called_once()
