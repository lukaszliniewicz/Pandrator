import tempfile
import threading
import time
import unittest
from unittest import mock

from sqlalchemy import text

from pandrator.web.api import create_app
from pandrator.web.db.database import BACKGROUND_AUTOCHECKPOINT_PAGES, Database
from pandrator.web.startup import StartupMaintenance
from tests.web_test_support import prepare_web_test_data_root


class StartupMaintenanceTests(unittest.TestCase):
    def test_maintenance_thread_does_not_block_application_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            uploads, enrollment = mock.Mock(), mock.Mock()
            uploads.cleanup_expired.return_value = 3
            started = threading.Event()
            release = threading.Event()

            def delayed_retention(_database, _paths, retention_days):
                self.assertEqual(30, retention_days)
                started.set()
                release.wait(120)
                return {"removed_sessions": 2}

            runner = StartupMaintenance(database, paths, uploads, enrollment)
            try:
                with mock.patch(
                    "pandrator.web.startup.apply_retention",
                    side_effect=delayed_retention,
                ):
                    before = time.monotonic()
                    runner.start()
                    elapsed = time.monotonic() - before
                    self.assertLess(elapsed, 0.5)
                    self.assertTrue(started.wait(30))
                    self.assertFalse(runner.completed)
                    release.set()
                    self.assertTrue(runner.wait(30))
                self.assertTrue(runner.completed)
            finally:
                release.set()
                runner.stop()
                if runner._thread is not None:
                    runner._thread.join(timeout=30)
                    self.assertFalse(runner._thread.is_alive())
                if runner._periodic_thread is not None:
                    runner._periodic_thread.join(timeout=30)
                    self.assertFalse(runner._periodic_thread.is_alive())
                database.dispose()

    @staticmethod
    def _autocheckpoint_pages(app):
        with app.extensions["pandrator"]["database"].session() as session:
            return session.execute(text("PRAGMA wal_autocheckpoint")).scalar_one()

    def test_application_starts_background_maintenance_only_when_enabled(self):
        with tempfile.TemporaryDirectory() as enabled_directory:
            prepare_web_test_data_root(enabled_directory)
            with (
                mock.patch("pandrator.web.startup.StartupMaintenance.start") as start,
                mock.patch(
                    "pandrator.web.transcription.quick_transcription.QuickTranscriptionService.start_maintenance"
                ) as quick_start,
            ):
                app = create_app(
                    data_root=enabled_directory,
                    testing=True,
                    background_maintenance=True,
                )
            try:
                start.assert_called_once_with()
                quick_start.assert_called_once_with()
                self.assertEqual(
                    BACKGROUND_AUTOCHECKPOINT_PAGES,
                    self._autocheckpoint_pages(app),
                )
            finally:
                app.extensions["pandrator"]["database"].dispose()

        with tempfile.TemporaryDirectory() as testing_directory:
            prepare_web_test_data_root(testing_directory)
            with (
                mock.patch("pandrator.web.startup.StartupMaintenance.start") as start,
                mock.patch(
                    "pandrator.web.transcription.quick_transcription.QuickTranscriptionService.start_maintenance"
                ) as quick_start,
            ):
                app = create_app(
                    data_root=testing_directory,
                    testing=True,
                )
            try:
                start.assert_not_called()
                quick_start.assert_not_called()
                self.assertEqual(1000, self._autocheckpoint_pages(app))
            finally:
                app.extensions["pandrator"]["database"].dispose()

    def test_one_maintenance_failure_does_not_skip_the_other_task(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            uploads, enrollment = mock.Mock(), mock.Mock()
            uploads.cleanup_expired.return_value = 4
            enrollment.cleanup.return_value = 2
            runner = StartupMaintenance(database, paths, uploads, enrollment)
            try:
                with mock.patch(
                    "pandrator.web.startup.apply_retention",
                    side_effect=RuntimeError("retention failed"),
                ):
                    result = runner.run()
                self.assertEqual(
                    {
                        "expired_uploads": 4,
                        "source_reset_cleanup": {},
                        "unfinished_dispatch_runs": 0,
                        "expired_enrollments": 2,
                        "ended_access": 0,
                        "old_plans": 0,
                        "unfinished_speech_plans": 0,
                        "unfinished_downloads": 0,
                        "discarded_sounds": 0,
                        "abandoned_work": 0,
                        "transcription_sound": 0,
                        "working_files": 0,
                        "deleted_voices": 0,
                        "raw_recordings": 0,
                        "rejected_repairs": 0,
                        "deleted_projects": {"attempted": 0, "complete": 0, "failed": 0},
                        "deleted_sources": 0,
                        "deleted_text": {
                            "project_copies": 0,
                            "request_receipts": 0,
                            "voice_previews": 0,
                            "voice_preview_jobs": 0,
                        },
                        "packed_bytes": 0,
                    },
                    result,
                )
                uploads.cleanup_expired.assert_called_once_with()
            finally:
                database.dispose()

    def test_a_program_that_runs_for_days_tidies_up_every_hour_and_every_day(self):
        runner = StartupMaintenance(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock())
        runner._completed.set()
        runner._stop = mock.Mock(wait=mock.Mock(side_effect=[False] * 50 + [True]))
        with (
            mock.patch.object(StartupMaintenance, "_hourly") as hourly,
            mock.patch.object(StartupMaintenance, "_daily") as daily,
        ):
            runner._periodic_purge()
        self.assertEqual((50, 2), (hourly.call_count, daily.call_count))


if __name__ == "__main__":
    unittest.main()
