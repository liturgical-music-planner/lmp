// Mode sélection de la vue mois : cocher un jour, une colonne ou tout, et compter. Sans JavaScript, on coche office par office.
{
const form = document.getElementById("selection");
const cases = s => [...form.querySelectorAll(`input[name=o]${s}`)];
form.querySelectorAll("[data-tout]").forEach(e => { e.closest("[hidden]").hidden = false; });
const compter = () => { form.querySelector("output").value = cases(":checked").length; };
form.addEventListener("change", e => {
  if (e.target.dataset.tout !== undefined) cases(e.target.dataset.tout).forEach(c => { c.checked = e.target.checked; });
  compter();
});
compter();
}
