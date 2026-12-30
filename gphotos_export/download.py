#!/usr/bin/env python3
"""Download all Google Photos in original quality via browser automation."""

import argparse
import logging
import sys
import time

from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import InvalidSessionIdException

from .utils import (
    create_driver, setup_logging, read_progress, save_progress, clean_url,
    organize_file, wait_for_download, human_delay, load_skiplist,
    SESSION_DIR, SESSION_DIR_BACKWARD, DOWNLOADS_DIR,
    STAGING_DIR, STAGING_DIR_BACKWARD,
    LASTDONE_FILE, LASTDONE_FILE_BACKWARD, SKIPLIST_FILE,
    GOOGLE_PHOTOS_URL, MAX_RETRIES, RETRY_BACKOFF_BASE,
    DOWNLOAD_TIMEOUT, MAX_SESSION_RECOVERY_ATTEMPTS,
)

log = logging.getLogger("download")

def _restart_driver(old_driver, headed, session_dir, staging_dir, resume_url):
    """Replace a failed browser session and reopen the current photo."""
    try:
        old_driver.quit()
    except Exception:
        log.debug("Failed to quit invalid browser session", exc_info=True)

    driver = create_driver(
        headed=headed,
        user_data_dir=session_dir,
        download_dir=staging_dir,
    )

    try:
        driver.get(resume_url)
        time.sleep(3)
        return driver
    except Exception:
        try:
            driver.quit()
        except Exception:
            log.debug("Failed to quit replacement browser", exc_info=True)
        raise

def _recover_driver(old_driver, headed, session_dir, staging_dir, resume_url):
    """Restart a failed browser session, with a bounded number of attempts."""
    for attempt in range(1, MAX_SESSION_RECOVERY_ATTEMPTS + 1):
        try:
            driver = _restart_driver(
                old_driver,
                headed=headed,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=resume_url,
            )
            log.info(
                "Browser session recovered (attempt %d/%d), resumed at %s",
                attempt, MAX_SESSION_RECOVERY_ATTEMPTS, resume_url,
            )
            return driver
        except Exception as e:
            log.error(
                "Browser recovery failed (attempt %d/%d): %s",
                attempt, MAX_SESSION_RECOVERY_ATTEMPTS, e,
            )
            if attempt < MAX_SESSION_RECOVERY_ATTEMPTS:
                time.sleep(5)

    raise RuntimeError(
        f"Could not recover browser session after "
        f"{MAX_SESSION_RECOVERY_ATTEMPTS} attempts"
    )

def _run_with_recovery(
    driver, operation, headed, session_dir, staging_dir, resume_url
):
    """Run a browser operation, recovering once if the session is invalid."""
    try:
        return driver, operation(driver)
    except InvalidSessionIdException:
        log.warning(
            "Invalid browser session; attempting recovery at %s",
            resume_url,
        )

    driver = _recover_driver(
        driver,
        headed=headed,
        session_dir=session_dir,
        staging_dir=staging_dir,
        resume_url=resume_url,
    )

    try:
        return driver, operation(driver)
    except InvalidSessionIdException as e:
        try:
            driver.quit()
        except Exception:
            pass
        raise RuntimeError(
            f"Browser session failed again after recovery at {resume_url}"
        ) from e

def get_latest_photo(driver):
    """Navigate to Google Photos and find the latest (most recent) photo URL."""
    driver.get(GOOGLE_PHOTOS_URL)
    time.sleep(3)
    ActionChains(driver).send_keys(Keys.ARROW_RIGHT).perform()
    time.sleep(1)
    url = driver.execute_script(
        "return document.activeElement.href || document.activeElement.toString()"
    )
    return url


def trigger_download(driver):
    """Press Shift+D to trigger Google Photos' native download."""
    ActionChains(driver).key_down(Keys.SHIFT).send_keys("d").key_up(Keys.SHIFT).perform()


def download_single(driver, staging_dir, downloads_dir, overwrite=False):
    """Download the currently viewed photo/video with retry logic."""
    for attempt in range(MAX_RETRIES):
        try:
            known = set(staging_dir.iterdir())
            trigger_download(driver)
            time.sleep(0.2)
            try:
                driver.find_element("xpath", "//div[contains(text(),'Video is still processing')]")
                log.warning("Video still processing, skipping: %s", driver.current_url)
                return "failed", None
            except InvalidSessionIdException:
                raise
            except Exception:
                pass
            downloaded = wait_for_download(staging_dir, DOWNLOAD_TIMEOUT, known)
            final_path = organize_file(downloaded, downloads_dir, driver, overwrite=overwrite)
            return "ok", final_path
        except InvalidSessionIdException:
            raise
        except TimeoutError:
            if attempt < MAX_RETRIES - 1:
                backoff = RETRY_BACKOFF_BASE ** attempt
                log.warning(
                    "Download timeout (attempt %d/%d), retrying in %ds: %s",
                    attempt + 1, MAX_RETRIES, backoff, driver.current_url,
                )
                time.sleep(backoff)
            else:
                log.error(
                    "Download failed after %d attempts: %s",
                    MAX_RETRIES, driver.current_url,
                )
                return "failed", None
        except Exception as e:
            if attempt < MAX_RETRIES - 1:
                backoff = RETRY_BACKOFF_BASE ** attempt
                log.warning(
                    "Download error (attempt %d/%d): %s — retrying in %ds",
                    attempt + 1, MAX_RETRIES, e, backoff,
                )
                time.sleep(backoff)
            else:
                log.error(
                    "Download failed after %d attempts: %s — %s",
                    MAX_RETRIES, driver.current_url, e,
                )
                return "failed", None
    return "failed", None


def _navigate(driver, current_url, direction, timeout=30):
    """Navigate to the next or previous photo.

    direction: "forward" (older->newer, left arrow) or "backward" (newer->older, right arrow)
    """
    if direction == "forward":
        label_keyword = "previous"
        arrow_key = Keys.ARROW_LEFT
        js_key = "ArrowLeft"
    else:
        label_keyword = "next"
        arrow_key = Keys.ARROW_RIGHT
        js_key = "ArrowRight"

    strategies = [
        # Strategy 1: Click the nav div via JS
        lambda: driver.execute_script(f"""
            var divs = document.querySelectorAll('div[aria-label]');
            for (var div of divs) {{
                var label = div.getAttribute('aria-label').toLowerCase();
                if (label.includes('{label_keyword}') &&
                    (label.includes('photo') || label.includes('video') || label.includes('view'))) {{
                    div.click(); return true;
                }}
            }}
            return false;
        """),
        # Strategy 2: Keyboard arrow on body
        lambda: (driver.execute_script("document.body.focus()"),
                 ActionChains(driver).send_keys(arrow_key).perform()),
        # Strategy 3: Direct keyboard press via JS
        lambda: driver.execute_script(f"""
            document.dispatchEvent(new KeyboardEvent('keydown', {{key: '{js_key}', bubbles: true}}));
        """),
    ]

    for i, strategy in enumerate(strategies):
        try:
            strategy()
        except InvalidSessionIdException:
            raise
        except Exception:
            continue

        # Wait for URL change
        for _ in range(timeout * 2):
            new_url = driver.current_url
            if clean_url(new_url) != clean_url(current_url):
                return True
            time.sleep(0.5)

        log.debug("Strategy %d didn't navigate, trying next", i + 1)

    return False


def navigate_next(driver, current_url, timeout=30):
    """Navigate forward in time (older -> newer)."""
    return _navigate(driver, current_url, "forward", timeout)


def navigate_backward(driver, current_url, timeout=30):
    """Navigate backward in time (newer -> older)."""
    return _navigate(driver, current_url, "backward", timeout)



def main():
    parser = argparse.ArgumentParser(description="Download Google Photos")
    parser.add_argument("--headed", action="store_true", help="Run with visible browser")
    parser.add_argument("--dry-run", action="store_true", help="Navigate but don't download")
    parser.add_argument(
        "--backward", action="store_true",
        help="Run as backward worker (newest to oldest, separate browser)",
    )
    args = parser.parse_args()

    setup_logging()

    if args.backward:
        session_dir = SESSION_DIR_BACKWARD
        staging_dir = STAGING_DIR_BACKWARD
        lastdone_file = LASTDONE_FILE_BACKWARD
        nav_fn = navigate_backward
        mode_label = "BACKWARD"
    else:
        session_dir = SESSION_DIR
        staging_dir = STAGING_DIR
        lastdone_file = LASTDONE_FILE
        nav_fn = navigate_next
        mode_label = "FORWARD"

    if not session_dir.exists():
        flag = " --backward" if args.backward else ""
        log.error("No session found. Run: gphotos-export-login%s", flag)
        sys.exit(1)

    start_url = None
    if lastdone_file.exists():
        saved_url = lastdone_file.read_text().strip()
        if saved_url:
            start_url = saved_url
            log.info("[%s] Resuming from: %s", mode_label, start_url)

    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    driver = create_driver(
        headed=args.headed,
        user_data_dir=session_dir,
        download_dir=staging_dir,
    )

    stats = {"downloaded": 0, "skipped": 0, "failed": 0}
    skiplist = load_skiplist(SKIPLIST_FILE)
    last_completed_url = None

    if skiplist:
        log.info("[%s] Loaded %d URLs to skip", mode_label, len(skiplist))

    try:
        # The forward worker needs the latest photo as its stop point.
        # The backward worker only needs it when there is no checkpoint.
        latest_url = None
        if not args.backward or start_url is None:
            driver, latest_url = _run_with_recovery(
                driver,
                get_latest_photo,
                headed=args.headed,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=GOOGLE_PHOTOS_URL,
            )

        if start_url is None:
            start_url = latest_url
            log.info("[%s] Starting from latest photo: %s", mode_label, start_url)

        if args.backward:
            stop_url = None
            if LASTDONE_FILE.exists():
                saved_stop = LASTDONE_FILE.read_text().strip()
                if saved_stop:
                    stop_url = saved_stop
                    log.info(
                        "[%s] Will stop at forward worker position: %s",
                        mode_label, stop_url,
                    )
        else:
            stop_url = latest_url
            log.info("[%s] Latest photo: %s", mode_label, stop_url)

        log.info("---")

        # Open the starting photo.
        def open_start(active_driver):
            active_driver.get(start_url)
            time.sleep(3)

        driver, _ = _run_with_recovery(
            driver,
            open_start,
            headed=args.headed,
            session_dir=session_dir,
            staging_dir=staging_dir,
            resume_url=start_url,
        )

        # Process the starting photo. A failed download must stop the worker.
        if not args.dry_run:
            driver, result = _run_with_recovery(
                driver,
                lambda active_driver: download_single(
                    active_driver, staging_dir, DOWNLOADS_DIR, overwrite=True
                ),
                headed=args.headed,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=start_url,
            )
            status, path = result

            if status == "ok":
                stats["downloaded"] += 1
                log.info("[%s] [%d] %s", mode_label, stats["downloaded"], path.name)
            elif status == "skipped":
                stats["skipped"] += 1
            else:
                stats["failed"] += 1
                log.error("[%s] Could not download starting photo; stopping.", mode_label)
                return

            last_completed_url = start_url
            save_progress(lastdone_file, last_completed_url)

        consecutive_errors = 0

        while True:
            # Read the current URL. If the session died, reopen the last
            # completed photo and retry this operation.
            driver, current_url = _run_with_recovery(
                driver,
                lambda active_driver: active_driver.current_url,
                headed=args.headed,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=last_completed_url or start_url,
            )

            if stop_url and clean_url(current_url) == clean_url(stop_url):
                log.info("[%s] Reached stop point, done!", mode_label)
                break

            if "photos.google.com" not in current_url:
                log.error("[%s] Navigated away from Google Photos: %s", mode_label, current_url)
                log.error("Session may have expired. Re-run gphotos-export-login to log in again.")
                break

            # Navigate and read the destination URL as one recoverable operation.
            def navigate_and_read(active_driver):
                nav_ok = nav_fn(active_driver, current_url)
                if not nav_ok:
                    return False, None
                return True, active_driver.current_url

            driver, navigation_result = _run_with_recovery(
                driver,
                navigate_and_read,
                headed=args.headed,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=current_url,
            )
            nav_ok, photo_url = navigation_result

            if not nav_ok:
                log.error("[%s] Navigation stuck at %s", mode_label, current_url)
                break

            # Skiplist entries are intentional skips, so they can advance progress.
            if clean_url(photo_url) in skiplist:
                log.info("[%s] Skipping (in skiplist): %s", mode_label, photo_url)
                stats["skipped"] += 1
                last_completed_url = photo_url
                if not args.dry_run:
                    save_progress(lastdone_file, last_completed_url)
                continue

            if args.dry_run:
                total = stats["downloaded"] + stats["skipped"] + stats["failed"] + 1
                log.info("[%s] [dry-run] [%d] %s", mode_label, total, photo_url)
                last_completed_url = photo_url
                human_delay()
                continue

            # If the session dies during this download, recovery reopens this
            # exact photo and retries the download rather than navigating past it.
            driver, result = _run_with_recovery(
                driver,
                lambda active_driver: download_single(
                    active_driver, staging_dir, DOWNLOADS_DIR, overwrite=False
                ),
                headed=args.headed,
                session_dir=session_dir,
                staging_dir=staging_dir,
                resume_url=photo_url,
            )
            status, path = result

            if status == "ok":
                stats["downloaded"] += 1
                consecutive_errors = 0
                log.info("[%s] [%d] %s", mode_label, stats["downloaded"], path.name)
            elif status == "skipped":
                stats["skipped"] += 1
                consecutive_errors = 0
            else:
                stats["failed"] += 1
                log.error(
                    "[%s] FAILED: %s. Stopping without advancing progress.",
                    mode_label, photo_url,
                )
                break

            last_completed_url = photo_url
            save_progress(lastdone_file, last_completed_url)
            human_delay()

            total = stats["downloaded"] + stats["failed"] + stats["skipped"]
            if total > 0 and total % 50 == 0:
                log.info(
                    "[%s] --- Progress: %d downloaded, %d skipped, %d failed ---",
                    mode_label, stats["downloaded"], stats["skipped"], stats["failed"],
                )

    except KeyboardInterrupt:
        log.info("[%s] Interrupted by user.", mode_label)
        if last_completed_url and not args.dry_run:
            save_progress(lastdone_file, last_completed_url)
            log.info("[%s] Saved progress at %s", mode_label, last_completed_url)

    except RuntimeError as e:
        log.error("[%s] Browser recovery failed: %s", mode_label, e)

    finally:
        log.info(
            "[%s] FINAL: %d downloaded, %d skipped, %d failed",
            mode_label,
            stats["downloaded"],
            stats["skipped"],
            stats["failed"],
        )
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    main()
