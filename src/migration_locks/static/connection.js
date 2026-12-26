// Says so when the server is gone, instead of showing a check that never ends.
document.addEventListener("htmx:sendError", () => show(true));
document.addEventListener("htmx:beforeOnLoad", () => show(false));

function show(isGone) {
  const message = document.getElementById("no-answer");
  if (message) message.hidden = !isGone;
}
