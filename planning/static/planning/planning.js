// Planning : fait tenir le tableau du mois dans la page, montre l'équipe complète, repère une personne ou
// les postes à pourvoir, change une affectation sur place.
// Sans JavaScript, tout reste affiché, le tableau défile et chaque nom ouvre son office.
{
const textes = document.currentScript.dataset, bulle = document.getElementById("bulle"), editeur = document.getElementById("affecter");
const tous = (s, r = document) => [...r.querySelectorAll(s)];
let zone, table, colonnes = [];
const VISIBLE = 0, REDUITE = 1, RESTE = 2; // rangs donnés par planning/mois.py

// Place disponible : prénoms seuls, puis les plus grandes équipes à deux noms et « +x », puis défilement.
const poser = (c, reduite) => {
  c.reduite = reduite;
  const seuil = reduite ? REDUITE : RESTE, titres = [...c.tete.children];
  let plus = false;
  for (const bloc of c.cases) {
    const caches = [];
    for (const e of bloc.querySelectorAll("[data-r]")) {
      e.hidden = +e.dataset.r >= seuil;
      if (e.hidden && e.matches(".p")) caches.push(e);
    }
    const bouton = bloc.querySelector(".plus"), vide = caches.some(e => e.matches(".vide"));
    bouton.hidden = !caches.length;
    bouton.textContent = "+" + caches.length;
    bouton.classList.toggle("vide", vide);
    bouton.setAttribute("aria-label", `${caches.length} ${textes.plus}${vide ? ", " + textes.vide : ""}`);
    plus ||= caches.length > 0;
  }
  titres.forEach(t => {
    t.dataset.n ??= t.style.gridColumn.match(/\d+/)[0];
    t.hidden = reduite && +t.dataset.r > VISIBLE;
    t.style.gridColumn = `span ${reduite ? (titres.length > 1 ? 1 : 2) : t.dataset.n}`;
  });
  for (const bloc of [c.tete, ...c.cases]) bloc.style.gridTemplateColumns = `repeat(${reduite ? 2 : c.n}, var(--pl))${plus ? " 1.65rem" : ""}`;
};
const ajuster = () => {
  cacher();
  if (!table) return;
  const trop = () => table.offsetWidth > zone.clientWidth + 1;
  zone.classList.remove("large", "serre");
  colonnes.forEach(c => poser(c, false));
  if (trop()) zone.classList.add("serre");
  while (trop()) {
    const c = colonnes.filter(c => !c.reduite && c.n > 2).sort((a, b) => b.n - a.n)[0];
    if (!c) break;
    poser(c, true);
  }
  zone.classList.toggle("large", trop());
  reperer();
};

const placer = (volet, a) => {
  const b = volet.getBoundingClientRect();
  volet.style.left = Math.max(8, Math.min(a.left, innerWidth - b.width - 8)) + "px";
  volet.style.top = Math.max(8, a.bottom + 6 + b.height > innerHeight ? a.top - b.height - 6 : a.bottom + 6) + "px";
};

// Équipe complète, au survol, au clavier ou au toucher du « +x ».
let minuteur, ancre;
const cacher = () => { clearTimeout(minuteur); ancre = null; if (bulle.matches(":popover-open")) bulle.hidePopover(); };
const montrer = bouton => {
  clearTimeout(minuteur);
  if (ancre === bouton) return;
  ancre = bouton;
  const bloc = bouton.closest(".gr"), fonctions = new Map(), titre = document.createElement("b");
  titre.textContent = bloc.dataset.titre;
  bloc.querySelectorAll(".p").forEach(p => {
    const copie = p.cloneNode(true);
    copie.hidden = false;
    fonctions.set(p.dataset.f, [...(fonctions.get(p.dataset.f) ?? []), copie]);
  });
  bulle.replaceChildren(titre, ...[...fonctions].map(([nom, gens]) => {
    const ligne = document.createElement("div"), f = document.createElement("span"), ps = document.createElement("span");
    f.className = "doux"; f.textContent = nom; ps.className = "ps"; ps.append(...gens); ligne.append(f, ps);
    return ligne;
  }));
  if (!bulle.matches(":popover-open")) bulle.showPopover();
  placer(bulle, bouton.getBoundingClientRect());
};
for (const type of ["pointerover", "focusin", "click"]) document.addEventListener(type, e => {
  if (type === "pointerover" && e.pointerType === "touch") return;
  const bouton = e.target.closest?.(".plus");
  if (bouton) montrer(bouton);
  else if (bulle.contains(e.target)) clearTimeout(minuteur);
  else if (ancre && type === "pointerover") { clearTimeout(minuteur); minuteur = setTimeout(cacher, 250); }
  else if (ancre) cacher();
});
document.addEventListener("keydown", e => e.key === "Escape" && cacher());
addEventListener("scroll", cacher, { passive: true });

// Repérer une personne, les postes à pourvoir (« vide ») ou les avertissements (« charge ») : le reste s'estompe.
let vue = "";
const reperer = () => {
  const grille = document.getElementById("grille");
  if (vue && !document.querySelector(`[data-qui="${vue}"]`)) vue = "";
  grille.classList.toggle("filtre", !!vue);
  tous("[data-qui]").forEach(b => b.setAttribute("aria-pressed", b.dataset.qui === vue));
  tous("[data-p]", grille).forEach(p => p.classList.toggle("vu", vue === "charge" ? p.matches(".charge") : p.dataset.p === vue));
  tous(".plus", grille).forEach(b => b.classList.toggle("vu", !!b.parentElement.querySelector(".vu[hidden]")));
};

// Liste directe des noms (écran des rôles) : taper filtre, flèches pour parcourir, Entrée prend le premier nom cherché.
const noms = f => tous(".attribution-noms button", f).filter(b => !b.hidden);
const simple = t => t.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
document.addEventListener("input", e => e.target.matches("[data-noms]") &&
  tous(".attribution-noms button", e.target.form).forEach(b => b.hidden = !simple(b.textContent).includes(simple(e.target.value))));
document.addEventListener("keydown", e => {
  const f = e.target.closest?.(".attribution-choix");
  if (!f) return;
  const liste = noms(f), i = liste.indexOf(e.target);
  if (e.key === "Enter" && e.target.matches("[data-noms]")) { e.preventDefault(); if (e.target.value.trim()) liste.find(b => b.value)?.click(); } // champ vide ou « À pourvoir » : rien
  else if (e.key === "ArrowDown") { e.preventDefault(); liste[i + 1]?.focus(); }
  else if (e.key === "ArrowUp") { e.preventDefault(); (liste[i - 1] ?? f.querySelector("[data-noms]")).focus(); }
});

// Changer une affectation sur place : le formulaire vient du serveur, HTMX l'envoie et remplace la grille.
let modifie;
const modifier = async nom => {
  const place = nom.getBoundingClientRect();
  modifie = nom.dataset.poste;
  editeur.replaceChildren();
  const ici = encodeURIComponent(location.pathname + location.search);
  await htmx.ajax("GET", `${modifie}?next=${ici}`, { target: editeur, swap: "innerHTML" });
  if (!editeur.firstElementChild) { document.dispatchEvent(new Event("attente")); location = nom.href; return; } // session expirée, office supprimé…
  cacher();
  editeur.showPopover();
  placer(editeur, place);
  editeur.querySelector("input[type=search], select").focus();
};
document.addEventListener("click", e => {
  if (e.ctrlKey || e.metaKey || e.shiftKey) return;
  const bouton = e.target.closest("[data-qui]"), nom = e.target.closest("[data-poste]");
  if (bouton) {
    vue = vue === bouton.dataset.qui ? "" : bouton.dataset.qui;
    reperer();
    if (vue === "vide" || vue === "charge") document.querySelector(`#grille .${vue}:not([hidden])`)?.scrollIntoView({ block: "center" });
  } else if (document.getElementById("selection")) return; // on coche : ne pas quitter la page
  else if (nom && window.htmx) { e.preventDefault(); modifier(nom); }
  else if (!e.target.closest("a, button, [popover]") && !getSelection().toString()) {
    // Le blanc d'une case ouvre l'office ; s'il y en a plusieurs, le plus proche du clic.
    const offices = e.target.closest("[data-o]") ? [e.target.closest("[data-o]")] : tous("[data-o]", e.target.closest("#grille td") ?? document.createElement("i"));
    const ecart = o => { const r = o.getBoundingClientRect(); return Math.max(r.top - e.clientY, e.clientY - r.bottom, 0); };
    const office = offices.sort((a, b) => ecart(a) - ecart(b))[0];
    if (office) { document.dispatchEvent(new Event("attente")); location = office.dataset.o; }
  }
});

let largeur = 0;
const observateur = new ResizeObserver(([z]) => { if (z.contentRect.width !== largeur) { largeur = z.contentRect.width; ajuster(); } });
const demarrer = () => {
  zone = document.querySelector(".defile");
  table = zone?.querySelector(".mois");
  colonnes = tous(".mois thead .gr").map(tete => ({ tete, n: +tete.dataset.n, cases: tous(`.mois tbody .gr[data-c="${tete.dataset.c}"]`) }));
  observateur.disconnect();
  if (zone) observateur.observe(zone);
  ajuster();
  reperer();
};
demarrer();
document.fonts?.ready.then(ajuster);
document.addEventListener("htmx:afterSettle", e => {
  if (e.detail.target.id === "affecter") return;
  if (editeur.matches(":popover-open")) editeur.hidePopover();
  demarrer();
  document.querySelector(`#grille [data-poste="${modifie}"]:not([hidden])`)?.focus({ preventScroll: true });
});

// Attribution : la grille remplacée garde ses lignes ouvertes, et le focus sur la date cliquée.
let ouverts = [], actif;
document.addEventListener("htmx:beforeSwap", () => { ouverts = tous("#grille details[open][id]").map(d => d.id); actif = document.activeElement?.id; });
document.addEventListener("htmx:afterSettle", () => {
  ouverts.forEach(id => { const d = document.getElementById(id); if (d) d.open = true; });
  if (ouverts.length && actif) document.getElementById(actif)?.focus({ preventScroll: true });
  ouverts = [];
});
}
