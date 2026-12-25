// « Préparer les programmes » : la ligne visée reçoit le chant cliqué dans le volet ; un brouillon s'enregistre à chaque choix.
{
const form = document.getElementById("maker-form"), liste = form.querySelector("[data-lignes]"), volet = document.querySelector(".maker-volet");
const champ = volet.querySelector("[type=search]"), moment = volet.querySelector("[name=moment]");
let cible, rang = 0;
const viser = li => {
  if (!li || li === cible) return;
  cible?.classList.remove("maker-cible");
  cible = li;
  rang = [...liste.children].indexOf(li);
  li.classList.add("maker-cible");
  const choix = li.querySelector("[name=moment]"), libre = choix.value === "custom";
  moment.value = libre ? "" : choix.value;
  volet.querySelector("[data-cible]").textContent = `${rang + 1}. ${libre ? li.querySelector("[name=custom]").value : choix.selectedOptions[0].text}`;
  champ.value = "";
  window.htmx?.trigger(champ, "maker");
};
["click", "focusin"].forEach(t => liste.addEventListener(t, e => { if (!e.target.closest("[data-bouger]")) viser(e.target.closest("li")); }));
liste.addEventListener("click", e => { if (e.target.closest("[data-cibler]")) champ.focus(); });
liste.addEventListener("change", e => { if (e.target.name === "moment" && cible?.contains(e.target)) { cible = null; viser(e.target.closest("li")); } });
volet.addEventListener("click", e => {
  const bouton = e.target.closest("[data-poser]");
  if (!bouton || !cible) return;
  const li = cible, n = rang, suivante = li.nextElementSibling, v = nom => li.querySelector(`[name=${nom}]`).value;
  const values = { maker: 1, select: bouton.dataset.poser, moment: v("moment"), custom: v("custom"), text: v("text") };
  htmx.ajax("GET", liste.dataset.ligne, { source: li, target: li, swap: "outerHTML", values }).then(() => { if (!suivante) viser(liste.children[n]); });
  viser(suivante); // tout de suite : un second clic vise déjà la ligne suivante
  suivante?.scrollIntoView({ block: "nearest" });
});

// Enregistrement. `attente` : envoi en cours, les liens patientent ; `sale` : rien n'a encore confirmé le dernier choix.
const brouillon = form.hasAttribute("hx-post");
let choix = 0, envoye = 0, attente = false, sale = false, ensuite;
const noter = () => {
  if (!brouillon) { // programme publié : envoi par le bouton ; `socle.js` avertit avant de quitter la page
    form.dataset.deplace = "1";
    form.querySelector("[name=version]").dispatchEvent(new Event("input", { bubbles: true }));
    return;
  }
  choix++;
  attente = sale = true;
  htmx.trigger(form, "maker");
};
form.addEventListener("change", noter);
new MutationObserver(() => { // chant posé, ligne ajoutée, retirée ou déplacée
  if (!liste.contains(cible)) { cible = null; viser(liste.children[Math.min(rang, liste.children.length - 1)]); }
  noter();
}).observe(liste, { childList: true, subtree: true });
form.addEventListener("htmx:beforeRequest", e => { if (e.detail.elt === form) envoye = choix; });
form.addEventListener("htmx:afterRequest", e => {
  if (e.detail.elt !== form) return;
  // Conflit de version : réponse 200, mais rien n'est enregistré.
  if (!e.detail.successful || document.querySelector("#maker-etat.warning")) { attente = false; ensuite = null; return; }
  if (envoye !== choix) return;
  attente = sale = false;
  partir();
});
// Notes de réunion : leur envoi, à part, retient les liens de la même façon.
const formNote = document.getElementById("maker-note"), note = formNote.elements.meeting;
let noteSue = note.value, noteEnvoyee;
const noteSale = () => note.value !== noteSue;
const partir = () => { if (ensuite && !attente && !noteSale()) location = ensuite; };
note.addEventListener("input", () => { formNote.querySelector("[role=status]").textContent = ""; });
formNote.addEventListener("htmx:beforeRequest", () => { noteEnvoyee = note.value; });
formNote.addEventListener("htmx:afterRequest", e => {
  if (!e.detail.successful) { ensuite = null; return; }
  noteSue = noteEnvoyee;
  partir();
});
// Écran étroit : les panneaux sont au-dessus du programme, donc repliés.
if (matchMedia("(max-width: 109.99rem)").matches) document.querySelectorAll(".maker-cote details").forEach(d => { d.open = false; });
document.addEventListener("click", e => {
  const lien = e.target.closest("a[href]");
  if (lien && !lien.closest("[hx-boost]") && (attente || noteSale())) { e.preventDefault(); ensuite = lien.href; }
}, true);
window.addEventListener("beforeunload", e => { if (sale || noteSale()) e.preventDefault(); });
viser([...liste.children].find(li => !li.querySelector("[name=song]").value && !li.querySelector("[name=text]").value) ?? liste.firstElementChild);
}
