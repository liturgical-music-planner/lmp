// Office : sous chaque champ « comme le type », la valeur du type choisi ; à la création, le programme suit aussi le
// type tant qu'on n'y a pas touché. L'ordre se range comme ailleurs (`socle.js`).
{
  const defauts = JSON.parse(document.getElementById("defauts").textContent), choix = document.getElementById("id_type");
  const liste = document.querySelector("[data-programme]");
  const ids = () => [...(liste?.querySelectorAll('[name="moments"]') || [])].map(c => c.value).join();
  const suivre = () => document.querySelectorAll("[data-ajouter]").forEach(b => { b.hidden = !!liste.querySelector(`[value="${b.dataset.ajouter}"]`); });
  const ajouter = pk => { const m = document.querySelector(`template[data-moment="${pk}"]`); if (m) liste.append(m.content.cloneNode(true)); };
  let duType = (defauts[choix.value]?.programme || []).join();
  // Les langues du type sont cochées, et le suivent tant qu'on n'y a pas touché.
  const langues = [...document.querySelectorAll('[name="langues"]')];
  const cochees = () => langues.filter(c => c.checked).map(c => c.value).sort().join();
  const triees = d => [...(d?.langues || [])].sort().join();
  let languesDuType = triees(defauts[choix.value]);
  const maj = () => {
    const d = defauts[choix.value] || {};
    for (const [nom, texte] of Object.entries(d.aides || {})) {
      const aide = document.getElementById(`id_${nom}_helptext`);
      if (aide) aide.textContent = texte;
    }
    if (d.langues && cochees() === languesDuType && triees(d) !== languesDuType) {
      langues.forEach(c => { c.checked = d.langues.includes(c.value); });
      langues[0]?.dispatchEvent(new Event("change", { bubbles: true }));
    }
    languesDuType = triees(d);
    if (!liste) return;
    if (!ids() || ids() === duType) { liste.replaceChildren(); (d.programme || []).forEach(ajouter); }
    duType = (d.programme || []).join();
    suivre();
  };
  liste?.closest("form").addEventListener("click", e => {
    const bouton = e.target.closest("[data-ajouter], [data-retirer]");
    if (!bouton) return;
    if (bouton.dataset.ajouter) ajouter(bouton.dataset.ajouter); else bouton.closest("li").remove();
    suivre();
    liste.dispatchEvent(new Event("change", { bubbles: true })); // formulaire modifié, pas encore enregistré
  });
  // Raccourcis « Tous » et « Semaine » de la répétition.
  document.querySelectorAll("[data-jours]").forEach(b => b.addEventListener("click", () => {
    const cases = [...document.querySelectorAll('[name="jours_semaine"]')];
    cases.forEach(c => { c.checked = b.dataset.jours.includes(c.value); });
    cases[0].dispatchEvent(new Event("change", { bubbles: true }));
  }));
  choix.addEventListener("change", maj);
  maj();
}
