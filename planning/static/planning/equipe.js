// Équipe d'un office : une personne choisie à un poste disparaît des autres listes, et les changements sont comptés.
// Le serveur refait le contrôle à l'enregistrement.
{
const maj = () => {
  const equipe = document.getElementById("equipe");
  if (!equipe) return;
  const listes = [...document.querySelectorAll("#postes select.personne")];
  for (const liste of listes) {
    const pris = new Set(listes.filter(l => l !== liste && (!equipe.dataset.double || l.dataset.fonction === liste.dataset.fonction)).map(l => l.value));
    for (const o of liste.options) o.hidden = o.disabled = !!o.value && !o.selected && pris.has(o.value);
  }
  const n = listes.filter(l => l.value !== document.getElementsByName("initial-" + l.name)[0].value).length;
  const etat = equipe.querySelector("[role=status]");
  etat.hidden = !n;
  etat.textContent = n > 1 ? etat.dataset.plusieurs.replace("%n", n) : etat.dataset.un;
};
document.addEventListener("change", e => e.target.matches("#postes select.personne") && maj());
document.addEventListener("htmx:afterSettle", maj);
maj();
}
