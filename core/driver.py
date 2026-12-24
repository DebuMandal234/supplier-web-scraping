import glob
import os
import shutil
import tempfile
import time

from selenium import webdriver
from selenium.webdriver.chrome.options import Options

PROFILE_PREFIX = "scraper-chrome-"
STALE_SECONDS = 24 * 3600     # leftovers of a crashed run older than this are removed


def _clean_leftovers():
    """Remove browser folders left behind by runs that crashed or were killed (older than 24 hours)."""
    tmp = tempfile.gettempdir()
    now = time.time()
    patterns = [PROFILE_PREFIX + "*", ".org.chromium.Chromium.*", ".com.google.Chrome.*"]
    for pat in patterns:
        for path in glob.glob(os.path.join(tmp, pat)):
            try:
                if now - os.path.getmtime(path) > STALE_SECONDS:
                    shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else os.remove(path)
            except OSError:
                pass


_xvfb = {}


def _virtual_screen():
    """Start an invisible virtual screen (Xvfb) once per run, so Chrome can run normally (not headless) on a
    server without a monitor. Nothing is shown anywhere."""
    import shutil as _sh
    import subprocess
    if os.environ.get("DISPLAY") or "proc" in _xvfb:
        return
    if not _sh.which("Xvfb"):
        raise RuntimeError("VIRTUAL_DISPLAY=true needs Xvfb: run  apt-get install -y xvfb")
    for n in range(99, 110):
        if os.path.exists(f"/tmp/.X{n}-lock"):
            continue
        proc = subprocess.Popen(["Xvfb", f":{n}", "-screen", "0", "1400x1000x24", "-nolisten", "tcp"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        if proc.poll() is None:
            _xvfb["proc"] = proc
            os.environ["DISPLAY"] = f":{n}"
            import atexit
            atexit.register(proc.terminate)       # the virtual screen closes with the program
            return
    raise RuntimeError("could not start the virtual screen (Xvfb)")


def _profile_in_use(path):
    """Chrome marks a profile in use with the SingletonLock link 'host-pid'."""
    lock = os.path.join(path, "SingletonLock")
    try:
        target = os.readlink(lock)
    except OSError:
        return False
    try:
        pid = int(target.rsplit("-", 1)[-1])
        os.kill(pid, 0)
        return True
    except (ValueError, OSError):
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):    # stale lock of a crash
            try:
                os.remove(os.path.join(path, name))
            except OSError:
                pass
        return False


def make_driver(headless: bool = False, block_images: bool = False, profile_name: str = ""):
    """Chrome driver. Selenium 4.6+ downloads the matching chromedriver automatically.
    block_images: the browser does not load photos (the scraper reads the photo links from the page anyway) -
    used for Flair, whose server blocks visitors that download many photos in a short time.
    Storage: Chrome gets its own temporary profile folder with a small cache (max 50 MB); the folder is deleted
    when the browser closes, and leftovers of crashed runs are removed at the next start."""
    _clean_leftovers()
    import config
    if not headless and config.VIRTUAL_DISPLAY:
        _virtual_screen()
    keep = False
    if profile_name and config.KEEP_SESSIONS:
        # one lasting browser profile per supplier: the login (cookies) is kept between runs, so a supplier
        # that asks for a captcha needs it only now and then (data/profiles/<supplier>)
        profile = os.path.join(config.DATA_DIR, "profiles", profile_name)
        os.makedirs(profile, exist_ok=True)
        if _profile_in_use(profile):       # e.g. listing and price update of one supplier at the same time
            profile = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
        else:
            keep = True
    else:
        profile = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
    opts = Options()
    if block_images:
        opts.add_experimental_option("prefs", {"profile.managed_default_content_settings.images": 2})
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument(f"--user-data-dir={profile}")
    opts.add_argument("--disk-cache-size=52428800")      # 50 MB cache at most
    opts.add_argument("--media-cache-size=10485760")
    opts.add_argument("--disable-breakpad")              # no crash-dump files
    opts.add_argument("--disable-crash-reporter")
    opts.add_argument("--window-size=1400,1000")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--lang=en-GB")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    try:
        driver = webdriver.Chrome(options=opts)
    except Exception:
        if not keep:
            shutil.rmtree(profile, ignore_errors=True)
        raise
    driver.set_page_load_timeout(60)

    quit_browser = driver.quit

    def quit_and_clean():
        try:
            quit_browser()
        finally:
            if keep:               # lasting supplier profile: keep the login, only the cache is limited
                return
            for _ in range(5):                # Chrome may need a moment to release its files
                shutil.rmtree(profile, ignore_errors=True)
                if not os.path.exists(profile):
                    break
                time.sleep(1)

    driver.quit = quit_and_clean
    return driver
