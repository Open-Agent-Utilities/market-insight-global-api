// The email link's fragment stays in the browser until the user submits the form.
const quotaToken = location.hash.slice(1);
if (/^[A-Za-z0-9_-]{43}$/.test(quotaToken)) {
  const field = document.getElementById("token");
  field.type = "hidden";
  field.value = quotaToken;
  document.getElementById("quota-code").hidden = true;
  history.replaceState(null, "", location.pathname);
}
