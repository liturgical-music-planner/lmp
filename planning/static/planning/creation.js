// Office : sous chaque champ « comme le type », la valeur du type choisi ; à la création, le programme suit aussi le
// type tant qu'on n'y a pas touché. L'ordre se range comme ailleurs (`socle.js`).
{
  const defauts = JSON.parse(document.getElementById("defauts").textContent), choix = document.getElementById("id_type");
  const liste = document.querySelector("[data-programme]");
  const ids = () => [...(liste?.querySelectorAll('[name="moments"]') || [])].map(c => c.value).join();
  const suivre = () => document.querySelectorAll("[data-ajouter]").forEach(b => { b.hidden = !!liste.querySelector(`[value="${b.dataset.ajouter}"]`); });
  const ajouter = pk => { const m = document.querySelector(`template[data-moment="${pk}"]`); if (m) liste.append(m.content.cloneNode(true)); };
  let duType = (defauts[choix.value]?.programme || []).join();
  const maj = () => {
    const d = defauts[choix.value] || {};
    for (const [nom, texte] of Object.entries(d.aides || {})) {
      const aide = document.getElementById(`id_${nom}_helptext`);
      if (aide) aide.textContent = texte;
    }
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
  choix.addEventListener("change", maj);
  maj();
}
