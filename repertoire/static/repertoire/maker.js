// « Préparer les programmes » : la ligne visée reçoit le chant cliqué dans la recherche ; un brouillon s'enregistre à chaque choix.
{
const form = document.getElementById("maker-form"), liste = form.querySelector("[data-lignes]"), volet = document.querySelector(".maker-volet");
const champ = volet.querySelector("[type=search]"), moment = volet.querySelector("[name=moment]");
const voisins = JSON.parse(document.getElementById("maker-voisins").textContent);
let cible, rang = 0;
const lire = li => { // nom du moment, tel que le programme l'enregistre ("" sans moment), et tel qu'il s'affiche
  const choix = li.querySelector("[name=moment]"), libre = choix.value === "custom" && li.querySelector("[name=custom]").value;
  const nom = choix.value === "custom" ? libre : choix.value && choix.selectedOptions[0].text;
  return { nom, titre: nom || choix.selectedOptions[0].text, pk: choix.value === "custom" ? "" : choix.value };
};
// Chants de l'office précédent et du suivant au même moment.
const rappeler = (zone, nom) => zone.querySelectorAll("[data-voisin]").forEach(e => { e.textContent = voisins[e.dataset.voisin][nom] || e.dataset.vide || ""; });
// Une ligne qui reprend la partition d'un moment déjà pourvu est faite (voir `relier` côté serveur).
const reprendre = () => [...liste.children].forEach(li => {
  const o = li.querySelector("[name=score] option[value=shared]");
  li.classList.toggle("maker-repris", !!o?.selected && [...liste.children].some(x => x.querySelector("[name=moment]").value === o.dataset.partage
    && x.querySelector("[name=song]").value && x.querySelector("[name=score]").value !== "shared"));
});
reprendre();
const habiller = li => {
  const { nom, titre } = lire(li);
  li.querySelector("[data-nom]").textContent = titre;
  li.querySelector("[data-texte]").textContent = li.querySelector("[name=text]").value;
  rappeler(li, nom);
};
// « Psaume : Ps 28 » dans les lectures du jour : la référence se lit à côté du titre.
const referencer = nom => {
  const lecture = nom && document.querySelector(".maker-references .references")?.innerText.split("\n").find(l => l.startsWith(`${nom} :`));
  volet.querySelector("[data-reference]").textContent = lecture ? lecture.slice(nom.length + 2).trim() : "";
};
// Références reçues d'AELF après le chargement de la page.
document.addEventListener("htmx:afterSettle", e => { if (cible && e.target.closest?.(".maker-references")) referencer(lire(cible).nom); });
const viser = li => {
  if (!li || li === cible) return;
  cible?.classList.remove("maker-cible");
  cible?.querySelector("[data-cibler]").removeAttribute("aria-current");
  cible = li;
  rang = [...liste.children].indexOf(li);
  li.classList.add("maker-cible");
  li.querySelector("[data-cibler]").setAttribute("aria-current", "true");
  const { nom, titre, pk } = lire(li);
  moment.value = pk;
  volet.querySelector("[data-cible]").textContent = titre;
  referencer(nom);
  rappeler(volet, nom);
  champ.value = "";
  window.htmx?.trigger(champ, "maker");
};
["click", "focusin"].forEach(t => liste.addEventListener(t, e => { if (!e.target.closest("[data-bouger]")) viser(e.target.closest("li")); }));
liste.addEventListener("click", e => { if (e.target.closest("[data-cibler]")) champ.focus(); });
liste.addEventListener("change", e => {
  const li = e.target.closest("li");
  habiller(li);
  reprendre();
  if (["moment", "custom"].includes(e.target.name) && li === cible) { cible = null; viser(li); }
});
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
new MutationObserver(faits => { // chant posé, ligne ajoutée, retirée ou déplacée
  if (faits.every(x => x.target.closest("[data-nom], [data-texte], [data-voisin]"))) return; // écrits par `habiller` : rien à enregistrer
  [...liste.children].forEach(habiller);
  reprendre();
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
document.addEventListener("click", e => {
  const lien = e.target.closest("a[href]");
  if (lien && lien.target !== "_blank" && !lien.closest("[hx-boost]") && (attente || noteSale())) { e.preventDefault(); ensuite = lien.href; }
}, true);
window.addEventListener("beforeunload", e => { if (sale || noteSale()) e.preventDefault(); });

// D'un office à l'autre : même position dans la page et dans la liste, mêmes blocs repliés.
const cle = document.querySelector(".maker-avec-liste") ? "maker-liste" : "maker-composer";
const panneau = () => document.querySelector(".maker-liste");
const plis = () => [...document.querySelectorAll("main details[id^=maker-]")];
window.addEventListener("pagehide", () => {
  const etat = { page: scrollY, liste: panneau()?.scrollTop, plis: Object.fromEntries(plis().map(d => [d.id, d.open])) };
  try { sessionStorage.setItem(cle, JSON.stringify(etat)); } catch { /* stockage refusé : la page s'ouvre en haut */ }
});
[...liste.children].forEach(habiller);
// Venu d'une case du récapitulatif : son moment est visé, et mis en évidence.
const demande = new URLSearchParams(location.search).get("moment");
const venu = demande === null ? null : [...liste.children].find(li => lire(li).nom === demande);
viser(venu ?? [...liste.children].find(li => !li.querySelector("[name=song]").value && !li.querySelector("[name=text]").value) ?? liste.firstElementChild);
let etat;
try { etat = document.referrer && new URL(document.referrer).pathname.startsWith(location.pathname.replace(/\d+\/$/, "")) && JSON.parse(sessionStorage.getItem(cle)); } catch { /* rien à reprendre */ }
if (etat) {
  plis().forEach(d => { if (d.id in etat.plis) d.open = etat.plis[d.id]; });
  if (panneau()) panneau().scrollTop = etat.liste;
  scrollTo(0, etat.page);
}
if (venu) {
  venu.classList.add("maker-venu");
  venu.scrollIntoView({ block: "center" });
}
const ici = panneau()?.querySelector("[aria-current]"), cadre = panneau()?.getBoundingClientRect(), place = ici?.getBoundingClientRect();
if (place?.height && (place.top < cadre.top || place.bottom > cadre.bottom)) panneau().scrollTop += place.top - cadre.top - cadre.height / 3;
}
