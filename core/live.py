"""'A person is needed' during a supplier login (captcha / check): the admin panel shows the server browser.

While a login waits for help, the job (any process) writes:
  data/live/<supplier>.json    {"state": "waiting", "since", "updated", "message", "width", "height"}
  data/live/<supplier>.jpg     the browser screen, refreshed every second
and reads the admin's clicks / typing from data/live/<supplier>.cmd (one JSON per line).
Live view (r69): when x11vnc is installed, the virtual screen is also shared on 127.0.0.1 (random password in
data/live/<supplier>.vnc, owner-only); the admin panel shows it with noVNC through its own login-protected
WebSocket, so the admin uses the real browser directly with mouse and keyboard. The admin panel
(webhook service, same server) reads and writes the same files. Everything is removed when the login ends.
"""
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import time
from datetime import datetime

import config

log = logging.getLogger("live")
DIR = os.path.join(config.DATA_DIR, "live")


def _p(supplier, ext):
    return os.path.join(DIR, f"{supplier}.{ext}")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ admin panel side
def state(supplier):
    try:
        with open(_p(supplier, "json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if time.time() - os.path.getmtime(_p(supplier, "json")) > 30:   # the job is gone
        return None
    return st


def all_states():
    out = {}
    for s in config.SUPPLIERS:
        st = state(s)
        if st:
            out[s] = st
    return out


def screen_path(supplier):
    return _p(supplier, "jpg")


def vnc_info(supplier):
    """Port + password of the live view (x11vnc) of a waiting login - only for the logged-in admin panel."""
    st = state(supplier)
    if not (st and st.get("vnc")):
        return None
    try:
        with open(_p(supplier, "vnc"), encoding="utf-8") as f:
            port, pw = f.read().split()[:2]
        return {"port": int(port), "password": pw}
    except (OSError, ValueError):
        return None


def send(supplier, cmd):
    """cmd: {"type": "click", "x", "y"} | {"type": "text", "text"} | {"type": "key", "key"}"""
    if not state(supplier):
        return False
    with open(_p(supplier, "cmd"), "a", encoding="utf-8") as f:
        f.write(json.dumps(cmd) + "\n")
    return True


# ------------------------------------------------------------------ job side
class Session:
    def __init__(self, supplier, driver, message):
        self.supplier, self.driver, self.message = supplier, driver, message
        self.since = _now()
        self.applied = 0
        self.vnc = None
        os.makedirs(DIR, exist_ok=True)
        for ext in ("cmd", "jpg", "vnc", "vncpw"):
            try:
                os.remove(_p(supplier, ext))
            except OSError:
                pass
        self._start_vnc()
        self.tick()

    def _start_vnc(self):
        """Live view: share the virtual screen with x11vnc (only on 127.0.0.1, random password), so the admin
        panel can show the real browser like remote desktop (noVNC). Without x11vnc: picture mode."""
        display = os.environ.get("DISPLAY")
        if not (config.LIVE_VIEW and display and shutil.which("x11vnc")):
            return
        port = None
        for p in range(5950, 6000):
            with socket.socket() as sk:
                try:
                    sk.bind(("127.0.0.1", p))
                    port = p
                    break
                except OSError:
                    continue
        if not port:
            return
        pw = secrets.token_hex(4)                 # VNC passwords are 8 characters
        pwfile = _p(self.supplier, "vncpw")
        fd = os.open(pwfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(pw + "\n")
        try:
            proc = subprocess.Popen(["x11vnc", "-display", display, "-localhost", "-rfbport", str(port),
                                     "-passwdfile", pwfile, "-forever", "-shared", "-noxdamage", "-quiet"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("[%s] live view not started: %s", self.supplier, e)
            return
        for _ in range(30):                       # wait until x11vnc listens (max 6 s)
            time.sleep(0.2)
            if proc.poll() is not None:
                break
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                self.vnc = proc
                break
            except OSError:
                continue
        if not self.vnc:
            log.warning("[%s] live view (x11vnc) did not start - the admin panel shows pictures", self.supplier)
            if proc.poll() is None:
                proc.terminate()
            return
        fd = os.open(_p(self.supplier, "vnc"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"{port} {pw}\n")
        log.info("[%s] live view ready for the admin panel", self.supplier)

    def tick(self):
        """Save the screen + state, apply the admin's clicks and typing."""
        try:
            png = self.driver.get_screenshot_as_png()
            tmp = _p(self.supplier, "tmp")
            try:
                from PIL import Image
                import io
                Image.open(io.BytesIO(png)).convert("RGB").save(tmp, "JPEG", quality=70)
            except Exception:
                with open(tmp, "wb") as f:
                    f.write(png)
            os.replace(tmp, _p(self.supplier, "jpg"))
            size = self.driver.execute_script("return [window.innerWidth, window.innerHeight]")
        except Exception as e:
            log.debug("live screenshot failed: %s", e)
            size = [0, 0]
        st = {"state": "waiting", "since": self.since, "updated": _now(), "message": self.message,
              "width": size[0], "height": size[1], "applied": self.applied,
              "vnc": bool(self.vnc and self.vnc.poll() is None)}
        with open(_p(self.supplier, "json") + ".tmp", "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(_p(self.supplier, "json") + ".tmp", _p(self.supplier, "json"))
        self._apply()

    def _apply(self):
        path = _p(self.supplier, "cmd")
        if not os.path.exists(path):
            return
        work = path + ".work"
        try:
            os.replace(path, work)
            with open(work, encoding="utf-8") as f:
                lines = f.read().splitlines()
            os.remove(work)
        except OSError:
            return
        for line in lines:
            try:
                c = json.loads(line)
                if c.get("type") == "click" and self._os_click(float(c["x"]), float(c["y"])):
                    pass
                elif c.get("type") == "click":
                    x, y = float(c["x"]), float(c["y"])
                    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                        args = {"type": kind, "x": x, "y": y}
                        if kind != "mouseMoved":
                            args.update({"button": "left", "buttons": 1 if kind == "mousePressed" else 0,
                                         "clickCount": 1})
                        self.driver.execute_cdp_cmd("Input.dispatchMouseEvent", args)
                        time.sleep(0.05)
                    try:
                        hit = self.driver.execute_script(
                            "const e=document.elementFromPoint(arguments[0],arguments[1]);"
                            "return e ? (e.tagName+' '+(e.src||e.id||e.className||'')).slice(0,120) : 'nothing'", x, y)
                    except Exception:
                        hit = "?"
                    log.info("[%s] admin panel click at %d,%d on %s (window %s)", self.supplier, x, y, hit,
                             self.driver.execute_script("return [innerWidth, innerHeight, devicePixelRatio]"))
                elif c.get("type") == "text":
                    import shutil
                    import subprocess
                    t = str(c.get("text") or "")[:200]
                    if os.environ.get("DISPLAY") and shutil.which("xdotool"):
                        subprocess.run(["xdotool", "type", "--delay", "60", t], timeout=30)
                    else:
                        self.driver.execute_cdp_cmd("Input.insertText", {"text": t})
                elif c.get("type") == "key" and c.get("key") in ("Enter", "Tab", "Backspace"):
                    k = c["key"]
                    codes = {"Enter": 13, "Tab": 9, "Backspace": 8}
                    for kind in ("keyDown", "keyUp"):
                        self.driver.execute_cdp_cmd("Input.dispatchKeyEvent", {
                            "type": kind, "key": k, "code": k, "windowsVirtualKeyCode": codes[k],
                            **({"text": "\r"} if k == "Enter" and kind == "keyDown" else {})})
                self.applied += 1
            except Exception as e:
                log.warning("[%s] admin panel input failed: %s", self.supplier, e)

    def _os_click(self, x, y):
        """Click like a real mouse on the server's (virtual) screen, the way a remote-desktop session does:
        xdotool moves the screen's mouse pointer and presses the button. Used when xdotool is installed
        (apt-get install -y xdotool) and Chrome runs on a screen (VIRTUAL_DISPLAY=true); else browser events."""
        import shutil
        import subprocess
        if not (os.environ.get("DISPLAY") and shutil.which("xdotool")):
            return False
        try:
            sx, sy, ow, oh, iw, ih = self.driver.execute_script(
                "return [screenX, screenY, outerWidth, outerHeight, innerWidth, innerHeight]")
            left = sx + max(0, (ow - iw) // 2)
            top = sy + max(0, oh - ih - max(0, (ow - iw) // 2))      # browser bar height
            px, py = int(left + x), int(top + y)
            subprocess.run(["xdotool", "mousemove", "--sync", str(px), str(py)], timeout=5, check=True)
            time.sleep(0.15)
            subprocess.run(["xdotool", "click", "1"], timeout=5, check=True)
            log.info("[%s] admin panel click at %d,%d (screen %d,%d)", self.supplier, x, y, px, py)
            return True
        except Exception as e:
            log.warning("[%s] screen click failed (%s) - using browser click", self.supplier, e)
            return False

    def close(self):
        if self.vnc and self.vnc.poll() is None:
            self.vnc.terminate()
            try:
                self.vnc.wait(5)
            except subprocess.TimeoutExpired:
                self.vnc.kill()
        self.vnc = None
        for ext in ("json", "jpg", "cmd", "vnc", "vncpw"):
            try:
                os.remove(_p(self.supplier, ext))
            except OSError:
                pass
