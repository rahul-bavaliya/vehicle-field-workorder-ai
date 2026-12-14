// Shared by the capture pages (served at /ui/common.js): default server address and the
// optional access code (VFW_ACCESS_CODE on the server), kept on this device.
window.VFW = (() => {
  const KEY = "vfw_access_code";
  const serverDefault = location.protocol.startsWith("http") ? location.origin : "http://localhost:8000";
  const code = () => localStorage.getItem(KEY) || "";
  const setCode = (v) => (v && v.trim() ? localStorage.setItem(KEY, v.trim()) : localStorage.removeItem(KEY));

  // Every request from these pages carries the code, if one is saved.
  const rawFetch = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    const c = code();
    if (!c) return rawFetch(input, init);
    const headers = new Headers(init.headers || {});
    headers.set("X-Access-Code", c);
    return rawFetch(input, { ...init, headers });
  };

  // Links opened outside fetch (recordings in a new tab) pass the code in the URL.
  const withCode = (url) => {
    const c = code();
    return c ? url + (url.includes("?") ? "&" : "?") + "code=" + encodeURIComponent(c) : url;
  };

  // Adds an "Access code" box at the top of the page when the server asks for one.
  async function accessBox(getServer) {
    const box = document.createElement("div");
    box.className = "card";
    box.style.display = "none";
    box.innerHTML = '<label for="vfwCode">Access code</label>' +
      '<input id="vfwCode" type="password" autocomplete="current-password" placeholder="Ask the field test lead" />' +
      '<div class="hint" id="vfwCodeState"></div>';
    document.body.insertBefore(box, document.body.children[1] || null);
    const input = box.querySelector("#vfwCode");
    const state = box.querySelector("#vfwCodeState");
    input.value = code();

    async function check() {
      const server = getServer();
      try {
        const status = await (await rawFetch(server + "/")).json();
        if (!status.access_code_required) { box.style.display = "none"; return true; }
        box.style.display = "block";
        const res = await fetch(server + "/memory/workorders?limit=1");
        const ok = res.status !== 401;
        state.textContent = ok ? "✓ Access code accepted" : "✗ Enter the access code to use this page";
        return ok;
      } catch (err) {
        state.textContent = `Server not reachable (${err.message})`;
        return false;
      }
    }
    input.addEventListener("change", () => { setCode(input.value); check(); });
    return check();
  }

  return { serverDefault, code, setCode, withCode, accessBox };
})();
