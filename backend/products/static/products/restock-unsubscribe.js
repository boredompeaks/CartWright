// Back-in-stock unsubscribe landing logic (#241): the signed credential
// rides in the URL fragment (never sent to the server or logged); this
// script reads it and POSTs it back in the body on an explicit click.
// Served as a same-origin static asset so it runs under script-src 'self'.
const parts = location.hash.slice(1).split("/");
const pk = parts[1], token = parts[2];
const btn = document.getElementById("u"), msg = document.getElementById("m");
if (pk && token) {
  btn.disabled = false;
  btn.onclick = async () => {
    const body = new URLSearchParams({preference_id: pk, token: token});
    const r = await fetch(location.pathname, {method: "POST", body: body});
    msg.textContent = r.ok ? "You have been unsubscribed."
      : "This unsubscribe link is invalid.";
  };
}
