// Buttons on a shared dashboard that act on the main Home Assistant through
// welkom's bridge (see bridge.py). On a card:
//
//   tap_action:
//     action: fire-dom-event
//     welkom_act: {entity_id: input_boolean.example, service: toggle}
//
// `entity_id` is the main instance's own. Each tap gets an id the main
// instance accepts once, and is sent once: a lost answer shows as unknown and
// is never retried, because a gate toggles.
(() => {
  const tapId = () =>
    (crypto.randomUUID && crypto.randomUUID()) ||
    Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
      b.toString(16).padStart(2, "0"),
    ).join("");
  const notify = (target, message) =>
    target.dispatchEvent(
      new CustomEvent("hass-notification", {
        detail: { message },
        bubbles: true,
        composed: true,
      }),
    );
  window.addEventListener("ll-custom", async (ev) => {
    const act = ev.detail && ev.detail.welkom_act;
    if (!act || !act.entity_id || !act.service) return;
    const target = ev.composedPath()[0] || document.body;
    const root = document.querySelector("home-assistant");
    const hass = root && root.hass;
    if (!hass) return notify(target, "Not connected to Home Assistant");
    try {
      const answer = await hass.callApi("POST", "welkom/act", {
        tap: tapId(),
        entity_id: act.entity_id,
        service: act.service,
        data: act.data,
      });
      if (!answer || !answer.allowed) {
        notify(target, (answer && answer.reason) || "Not allowed");
      }
    } catch (err) {
      const reason = err && err.body && err.body.reason;
      notify(target, reason || "Not sure it happened: look before tapping again");
    }
  });
})();
