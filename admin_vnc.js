// Live view of the server browser (noVNC): the admin uses the real browser with mouse and keyboard.
// Shown inside the admin panel's login window; tells the panel (postMessage) when it closes or can't start.
const supplier = new URLSearchParams(location.search).get("s") || "";
const status = document.getElementById("status");
const tell = (state) => parent.postMessage({ liveView: state, supplier }, location.origin);
const show = (text) => { status.textContent = text; status.classList.remove("hide"); };

let RFB;
try {
  RFB = (await import("/admin/novnc/core/rfb.js")).default;
} catch (e) {
  show("Live view is not installed on the server – showing pictures instead.");
  tell("failed");
  throw e;
}

let password = "";
try {
  const r = await fetch(`/admin/api/live/${encodeURIComponent(supplier)}/vnc-info`, { cache: "no-store" });
  if (!r.ok) throw new Error("no live view");
  password = (await r.json()).password;
} catch (e) {
  show("The live view is not available for this login – showing pictures instead.");
  tell("failed");
  throw e;
}

const url = `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/admin/api/live/${encodeURIComponent(supplier)}/vnc`;
let connected = false;
const rfb = new RFB(document.getElementById("screen"), url, { credentials: { password } });
rfb.scaleViewport = true;      // the whole browser fits in the window
rfb.resizeSession = false;
rfb.focusOnClick = true;
rfb.addEventListener("connect", () => {
  connected = true;
  status.classList.add("hide");
  rfb.focus();
  tell("connected");
});
rfb.addEventListener("credentialsrequired", () => rfb.sendCredentials({ password }));
rfb.addEventListener("securityfailure", () => { show("Live view refused the connection."); tell("failed"); });
rfb.addEventListener("disconnect", () => {
  show(connected ? "The login screen has closed." : "Could not connect – showing pictures instead.");
  tell(connected ? "closed" : "failed");
});
