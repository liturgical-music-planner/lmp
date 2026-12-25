// Comportements communs : confirmations, « tout cocher », droits d'une personne.
// Sans JavaScript, une suppression passe par sa page de confirmation et les cases se cochent une à une.
{
const fenetre = document.getElementById("confirmation");
const tous = (s, r = document) => [...r.querySelectorAll(s)];
const ouvrir = (titre, contenu) => {
  fenetre.querySelector("h2").textContent = titre;
  fenetre.querySelector("div").replaceChildren(...contenu);
  marquer();
  fenetre.showModal();
};

// Message envoyé avec extra_tags="fenetre" : grande fenêtre au chargement (il reste aussi dans #messages).
const grands = tous("#messages .message.fenetre");
if (grands.length) {
  const actions = document.createElement("p"), noter = document.createElement("button");
  actions.className = "actions";
  noter.className = "b plein"; noter.textContent = fenetre.dataset.note;
  noter.onclick = () => fenetre.close();
  actions.append(noter);
  ouvrir(fenetre.dataset.prevenir, [...grands.map(m => Object.assign(document.createElement("p"), { className: "grand", textContent: m.textContent.replace(`${fenetre.dataset.prevenir} :\n`, "") })), actions]);
}

// Signe d'attente, seulement si la suite tarde. Un autre script qui change de page le demande par l'événement « attente ».
const attente = document.getElementById("attente");
let minuteur, relance;
const finir = () => { clearTimeout(minuteur); clearTimeout(relance); attente.textContent = ""; };
const attendre = () => { finir(); minuteur = setTimeout(() => { attente.textContent = attente.dataset.texte; }, 300); };
document.addEventListener("attente", attendre);
// Changements non enregistrés : demander avant de quitter la page. Vaut pour tout formulaire qui enregistre ; ceux qui
// cherchent ou filtrent (GET) et les fenêtres par-dessus la page ne comptent pas.
const touches = new WeakSet();
let partir = false;
const toucher = e => { const f = e.target.dataset.filtre === undefined && e.target.form; if (f) touches.add(f); };
document.addEventListener("input", toucher);
document.addEventListener("change", toucher);
document.addEventListener("click", e => { const f = e.target.closest("[data-bouger]")?.closest("form"); if (f) { touches.add(f); f.dataset.deplace = "1"; } });
const change = c => {
  if (!c.name || c.disabled) return false;
  if (c.type === "checkbox" || c.type === "radio") return c.checked !== c.defaultChecked;
  if (c.type === "file") return c.files.length > 0;
  if (c.type === "select-one") return c.selectedIndex !== Math.max(0, [...c.options].findLastIndex(o => o.defaultSelected));
  if (c.type === "select-multiple") return [...c.options].some(o => o.selected !== o.defaultSelected);
  return "defaultValue" in c && c.type !== "hidden" && c.type !== "search" && c.value !== c.defaultValue;
};
const nonEnregistres = () => tous("main form").filter(f => f.method === "post" && !f.matches(".lot-barre") && !f.closest("[popover], dialog")
  && (f.querySelector(".errorlist") || touches.has(f) && (f.dataset.deplace || [...f.elements].some(change))));
// Un bouton nommé peut vouloir dire Accepter ou Refuser, un rouge supprime, et un visiteur envoie une demande : on ne devine pas.
const boutonEnregistrer = f => f.dataset.confirmer || document.body.classList.contains("visiteur") ? null
  : [...f.elements].find(c => c.type === "submit" && !c.name && !c.disabled && !c.classList.contains("danger"));
const signalerEchec = () => {
  const avis = document.createElement("p");
  avis.className = "message error"; avis.setAttribute("role", "alert"); avis.textContent = attente.dataset.echec;
  document.getElementById("messages").replaceChildren(avis);
  avis.scrollIntoView({ block: "center" });
};
const enregistrerPuis = async (f, bouton, lien) => {
  fenetre.close();
  if (!f.reportValidity()) return;
  // L'équipe d'un office (data-double) pose ses propres questions et peut être refusée : envoi ordinaire.
  if (f.hasAttribute("hx-post") || "double" in f.dataset || [...f.elements].some(c => c.type === "file" && c.files.length)) return f.requestSubmit(bouton);
  attendre();
  // `f.action` peut être masqué par un champ nommé « action ».
  const donnees = new FormData(f, bouton);
  bouton.disabled = true;
  const reponse = await fetch(f.getAttribute("action") || location.href, { method: "POST", body: donnees, redirect: "manual" }).catch(() => null);
  bouton.disabled = false;
  if (reponse?.type === "opaqueredirect") { partir = true; location = lien.href; } // le message Django attend la page suivante
  else if (reponse) f.requestSubmit(bouton); // saisie refusée : la page revient avec ses erreurs
  else { // réseau coupé : peut-être déjà enregistré, ne rien renvoyer de soi-même
    finir();
    signalerEchec();
  }
};
const demanderDepart = (lien, formulaires) => {
  const texte = document.createElement("p"), actions = document.createElement("p"), rester = document.createElement("button"), quitter = document.createElement("button");
  texte.textContent = fenetre.dataset.perdre;
  actions.className = "actions";
  rester.className = "b"; rester.textContent = fenetre.dataset.rester;
  quitter.className = "b danger"; quitter.textContent = fenetre.dataset.partir;
  rester.onclick = () => { fenetre.close(); formulaires[0].scrollIntoView({ block: "nearest" }); };
  quitter.onclick = () => { fenetre.close(); partir = true; attendre(); location = lien.href; };
  const bouton = formulaires.length === 1 && boutonEnregistrer(formulaires[0]);
  if (bouton) {
    const garder = document.createElement("button");
    garder.className = "b plein"; garder.textContent = fenetre.dataset.enregistrer;
    garder.onclick = () => enregistrerPuis(formulaires[0], bouton, lien);
    actions.append(garder);
  }
  actions.append(rester, quitter);
  ouvrir(fenetre.dataset.quitter, [texte, actions]);
};
// Fermeture de l'onglet, retour arrière : le navigateur pose la question avec ses propres mots.
window.addEventListener("beforeunload", e => { if (!partir && nonEnregistres().length) e.preventDefault(); });
window.addEventListener("pageshow", () => { partir = false; });

// Sur `window`, donc après tous les autres : un geste retenu (confirmation, HTMX…) est déjà annulé.
window.addEventListener("click", e => {
  const lien = e.target.closest?.("a[href]");
  if (!lien || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || lien.target || lien.hasAttribute("download")) return;
  const meme = lien.pathname === location.pathname && lien.search === location.search;
  if (meme && lien.hash) return;
  // « Annuler », dans le formulaire même, dit déjà qu'on abandonne.
  const changes = nonEnregistres(), perdus = changes.filter(f => !f.contains(lien));
  if (perdus.length) { e.preventDefault(); demanderDepart(lien, perdus); return; }
  if (changes.length) partir = true;
  if (lien.origin !== location.origin) return;
  attendre();
  // Demande perdue en route (réseau instable) : la refaire une fois, comme on le ferait en cliquant de nouveau.
  relance = setTimeout(() => { location = lien.href; }, 8000);
});
window.addEventListener("submit", e => { if (!e.defaultPrevented && !e.target.target && !e.submitter?.formTarget && e.target.method !== "dialog") { partir = true; attendre(); } });
document.addEventListener("htmx:beforeRequest", attendre);
document.addEventListener("htmx:afterRequest", finir);
// HTMX n'affiche rien d'une réponse en erreur : sans ce message, le clic semblerait ignoré.
document.addEventListener("htmx:responseError", signalerEchec);
document.addEventListener("htmx:sendError", signalerEchec);
window.addEventListener("pageshow", finir); // retour arrière : la page revient telle qu'elle était
window.addEventListener("keydown", e => { if (e.key === "Escape") finir(); }); // chargement interrompu
window.navigation?.addEventListener("navigateerror", finir);

// <form data-confirmer="texte"> : demande avant d'envoyer. En phase de capture, pour passer avant HTMX.
let accord;
document.addEventListener("submit", e => {
  const texte = e.target.dataset.confirmer, bouton = e.submitter;
  if (!texte || accord === e.target) { accord = null; return; }
  e.preventDefault();
  e.stopImmediatePropagation();
  const actions = document.createElement("p"), oui = document.createElement("button"), non = document.createElement("button");
  actions.className = "actions";
  oui.className = "b danger"; oui.textContent = bouton?.textContent.trim() || fenetre.dataset.oui;
  non.className = "b"; non.textContent = fenetre.dataset.non;
  // Envoi au changement d'une case (data-envoyer) : renoncer, de quelque façon que ce soit, la remet comme avant.
  const annuler = () => { if (e.target.querySelector("[data-envoyer]")) e.target.reset(); };
  fenetre.addEventListener("close", annuler, { once: true });
  oui.onclick = () => { fenetre.removeEventListener("close", annuler); fenetre.close(); accord = e.target; e.target.requestSubmit(bouton); };
  non.onclick = () => fenetre.close();
  actions.append(oui, non);
  ouvrir(texte, [actions]);
}, true);

// <a data-fenetre> : le formulaire de la page de confirmation s'affiche dans une fenêtre.
document.addEventListener("click", async e => {
  const lien = e.target.closest("a[data-fenetre]");
  if (!lien || e.ctrlKey || e.metaKey || e.shiftKey) return;
  e.preventDefault();
  attendre();
  const reponse = await fetch(lien.href).catch(() => null);
  const page = reponse?.ok && new DOMParser().parseFromString(await reponse.text(), "text/html");
  finir();
  const formulaire = page && page.querySelector("main form");
  if (!formulaire) { attendre(); location = lien.href; return; } // session expirée, accès refusé…
  formulaire.action = lien.href;
  formulaire.classList.remove("carte");
  ouvrir(page.querySelector("h1").textContent, [...page.querySelectorAll("main > p"), formulaire]);
  const { cible } = lien.dataset;
  if (!cible || !window.htmx) return;
  // Ne remplacer que cette partie : le reste de la page garde son état (défilement, PDF ouvert…).
  const reglages = { post: lien.href, target: cible, select: cible, "select-oob": "#messages", swap: "outerHTML show:none" };
  Object.entries(reglages).forEach(([nom, valeur]) => formulaire.setAttribute(`hx-${nom}`, valeur));
  formulaire.addEventListener("htmx:afterRequest", () => fenetre.close());
  htmx.process(formulaire);
});
fenetre.addEventListener("click", e => {
  if (e.target === fenetre || e.target.closest(".actions a")) { e.preventDefault(); fenetre.close(); }
});

// « Réduire », en bas d'un bloc déplié, ramène à ce qui l'ouvre.
document.addEventListener("click", e => {
  const bloc = e.target.closest("[data-replier]")?.closest("details");
  if (!bloc) return;
  bloc.open = false;
  bloc.firstElementChild.focus({ preventScroll: true });
  bloc.scrollIntoView({ block: "nearest" });
});

// Menu du téléphone : se referme dès le choix d'une page, sans attendre qu'elle remplace celle-ci.
const menu = document.getElementById("menu");
menu?.addEventListener("click", e => { if (e.target.closest("a") && menu.matches(":popover-open")) menu.hidePopover(); });

// Droits d'une personne : choisir un modèle coche ses droits ; l'écart avec les modèles cochés est signalé.
const droits = tous(".pilule[data-modeles]");
const modeles = tous("[data-modele] input");
const donne = (d, m) => d.dataset.modeles.split(" ").includes(m.closest("[data-modele]").dataset.modele);
const afficher = d => {
  const base = modeles.some(m => m.checked && donne(d, m)), coche = d.querySelector("input").checked, texte = d.closest("[data-ajoute]").dataset;
  d.querySelector("small").textContent = coche === base ? "" : coche ? texte.ajoute : texte.retire;
};
droits.forEach(d => { d.querySelector("input").addEventListener("change", () => afficher(d)); afficher(d); });
modeles.forEach(m => m.addEventListener("change", () => {
  if (m.checked) droits.filter(d => donne(d, m)).forEach(d => { const c = d.querySelector("input"); if (!c.disabled) c.checked = true; });
  droits.forEach(afficher);
}));

// Fenêtre « appliquer le modèle » : le bouton compte les personnes cochées.
tous("[data-appliquer]").forEach(f => {
  const cases = tous("input[name=comptes]", f), n = f.querySelector("[data-n]");
  cases.forEach(c => c.addEventListener("change", () => { n.textContent = cases.filter(x => x.checked).length; }));
});

// Formulaire avec un fichier : barre de progression, et tout reste bloqué jusqu'à la réponse. « Annuler » quitte la page et arrête l'envoi.
document.addEventListener("submit", e => {
  const form = e.target;
  if (e.defaultPrevented || ![...form.elements].some(c => c.type === "file" && c.files.length)) return;
  e.preventDefault();
  form.querySelector(".envoi")?.remove();
  const suivi = document.createElement("div"), texte = document.createElement("span"), place = form.querySelector(".actions:last-of-type") ?? form.lastElementChild;
  suivi.className = "envoi"; texte.setAttribute("role", "status"); suivi.append(texte); place.before(suivi);
  // Inutile d'envoyer des centaines de Mo que le serveur refusera.
  const [champ, trop] = [...form.elements].filter(c => c.dataset.max).flatMap(c => [...c.files].map(f => [c, f])).find(([c, f]) => f.size > c.dataset.max * 1048576) ?? [];
  if (trop) { suivi.classList.add("error"); texte.textContent = (champ.dataset.trop ?? attente.dataset.trop).replace("MAX", champ.dataset.max).replace("NOM", () => trop.name); return; }
  const donnees = new FormData(form, e.submitter), envoi = new XMLHttpRequest(), bloques = [...form.elements].filter(c => !c.disabled);
  const barre = document.createElement("progress"), part = document.createElement("b");
  barre.max = 1; barre.value = 0; barre.setAttribute("aria-label", attente.dataset.envoi);
  suivi.append(part, barre);
  texte.textContent = attente.dataset.envoi;
  bloques.forEach(c => { c.disabled = true; });
  const echouer = () => { bloques.forEach(c => { c.disabled = false; }); barre.remove(); part.remove(); texte.textContent = attente.dataset.echec; suivi.classList.add("error"); };
  envoi.upload.onprogress = p => { if (p.lengthComputable) { barre.value = p.loaded / p.total; part.textContent = `${Math.floor(100 * barre.value)} %`; } };
  envoi.upload.onload = () => { barre.removeAttribute("value"); part.textContent = ""; texte.textContent = attente.dataset.examen; };
  envoi.onerror = echouer;
  envoi.onload = () => {
    const suite = envoi.getResponseHeader("X-Suite");
    if (suite) { partir = true; location = suite; return; }
    // Formulaire refusé : il revient avec ses erreurs.
    const nouveau = envoi.status === 200 && new DOMParser().parseFromString(envoi.responseText, "text/html").querySelector("main form[enctype]");
    if (!nouveau) { echouer(); return; }
    form.replaceWith(nouveau);
    completerTout(nouveau);
    marquer();
    (nouveau.querySelector("[aria-invalid=true], .errorlist") ?? nouveau).scrollIntoView({ block: "center" });
  };
  envoi.open("POST", form.action);
  envoi.setRequestHeader("X-Envoi", "1");
  envoi.send(donnees);
});

// Liste à réordonner [data-lignes] : monter, descendre ou retirer une ligne. L'ordre envoyé est celui de la page.
document.addEventListener("click", e => {
  const bouton = e.target.closest("[data-bouger]");
  if (!bouton) return;
  const ligne = bouton.closest("li"), sens = +bouton.dataset.bouger;
  if (!sens) { (ligne.nextElementSibling ?? ligne.previousElementSibling)?.querySelector("[data-bouger='0']").focus(); ligne.remove(); return; }
  const autre = sens < 0 ? ligne.previousElementSibling : ligne.nextElementSibling;
  if (!autre) return;
  autre[sens < 0 ? "before" : "after"](ligne);
  bouton.focus();
});

// Poignée [data-poignee] : glisser une ligne, ou la déplacer avec les flèches. Dans une liste [data-ranger], l'ordre
// s'enregistre aussitôt ; dans un formulaire, il part avec lui.
let rangement = Promise.resolve(); // l'un après l'autre : le dernier ordre vu est le dernier enregistré
const ranger = liste => { rangement = rangement.then(() => enregistrer(liste)); };
const enregistrer = async liste => {
  const formulaire = liste.closest("form");
  if (!liste.dataset.ranger) { if (formulaire) { touches.add(formulaire); formulaire.dataset.deplace = "1"; } return; }
  const donnees = new FormData();
  donnees.set("csrfmiddlewaretoken", document.querySelector("[name=csrfmiddlewaretoken]").value);
  [...liste.children].forEach(li => donnees.append("ordre", li.dataset.id));
  const reponse = await fetch(liste.dataset.ranger, { method: "POST", body: donnees, redirect: "manual" }).catch(() => null);
  const avis = document.createElement("p"), bon = reponse?.type === "opaqueredirect";
  avis.className = `message ${bon ? "success" : "error"}`; avis.setAttribute("role", bon ? "status" : "alert");
  avis.textContent = attente.dataset[bon ? "range" : "echec"];
  document.getElementById("messages").replaceChildren(avis);
};
const milieu = li => { const b = li.getBoundingClientRect(); return b.top + b.height / 2; };
document.addEventListener("pointerdown", e => {
  const ligne = e.target.closest("[data-poignee]")?.closest("li");
  if (!ligne || e.button) return;
  e.preventDefault();
  e.target.closest("[data-poignee]").focus();
  let bouge = false;
  ligne.classList.add("glisse");
  // Ce sont les voisines qui passent de l'autre côté : retirée de la page, la ligne tenue perdrait le doigt.
  const suivre = p => {
    if (p.clientY < 70) window.scrollBy(0, -14);
    else if (p.clientY > innerHeight - 90) window.scrollBy(0, 14);
    for (let v; (v = ligne.nextElementSibling) && p.clientY > milieu(v); bouge = true) ligne.before(v);
    for (let v; (v = ligne.previousElementSibling) && p.clientY < milieu(v); bouge = true) ligne.after(v);
  };
  const lacher = () => {
    ligne.classList.remove("glisse");
    ["pointermove", "pointerup", "pointercancel"].forEach(t => window.removeEventListener(t, t === "pointermove" ? suivre : lacher));
    if (bouge) ranger(ligne.parentElement);
  };
  window.addEventListener("pointermove", suivre); window.addEventListener("pointerup", lacher); window.addEventListener("pointercancel", lacher);
});
document.addEventListener("keydown", e => {
  const ligne = e.target.closest?.("[data-poignee]")?.closest("li"), haut = e.key === "ArrowUp";
  if (!ligne || !haut && e.key !== "ArrowDown") return;
  e.preventDefault();
  const voisine = haut ? ligne.previousElementSibling : ligne.nextElementSibling;
  if (!voisine) return;
  voisine[haut ? "before" : "after"](ligne);
  e.target.focus();
  ranger(ligne.parentElement);
});

// Détail d'un champ (.aide), affiché par le style : Échap le ferme jusqu'à ce qu'on quitte l'icône.
document.addEventListener("keydown", e => { if (e.key === "Escape") tous(".aide:is(:hover, :focus-within)").forEach(a => a.classList.add("fermee")); });
// En bas d'écran (menu rapide du mobile compris), le détail s'ouvre au-dessus de l'icône.
["pointerover", "focusin"].forEach(t => document.addEventListener(t, e => {
  const aide = e.target.closest?.(".aide"), bulle = aide?.querySelector("[role=tooltip]");
  if (!bulle) return;
  aide.classList.remove("dessus");
  const bas = innerHeight - (document.querySelector(".bas")?.offsetHeight || 0);
  aide.classList.toggle("dessus", bulle.getBoundingClientRect().bottom > bas);
}));
["pointerout", "focusout"].forEach(t => document.addEventListener(t, e => {
  const aide = e.target.closest?.(".aide");
  if (!aide?.contains(e.relatedTarget)) aide?.classList.remove("fermee");
}));

// Entrée dans une recherche de chant choisit le premier résultat, au lieu d'envoyer tout le formulaire.
// Rien si la liste affichée répond encore à un texte précédent.
document.addEventListener("keydown", e => {
  if (e.key !== "Enter" || !e.target.matches("[data-lignes] input, [data-choix] input")) return;
  e.preventDefault();
  const liste = e.target.closest("li, [data-choix]").querySelector(".choisir");
  if (e.target.type === "search" && liste?.dataset.q === e.target.value.trim()) liste.querySelector("button, [type=radio]")?.click();
});

// « Tout cocher » d'un bloc [data-lot] : le bouton décoche quand tout est déjà coché.
const cases = bouton => bouton.dataset.pour ? tous(`input[name=ids][form="${bouton.dataset.pour}"]`) : tous("[type=checkbox]:not(:disabled)", bouton.closest("[data-lot]"));
const compter = () => tous("button[data-tout]").forEach(bouton => {
  const c = cases(bouton);
  bouton.hidden = !c.length;
  bouton.textContent = bouton.dataset[c.every(x => x.checked) ? "rien" : "tout"];
});
document.addEventListener("click", e => {
  const bouton = e.target.closest("button[data-tout]");
  if (!bouton) return;
  const toutes = cases(bouton), coche = !toutes.every(x => x.checked);
  toutes.filter(x => x.checked !== coche).forEach(x => { x.checked = coche; x.dispatchEvent(new Event("change", { bubbles: true })); });
});
// Une case de jour d'un agenda coche tous les offices de ce jour.
document.addEventListener("change", e => {
  if (e.target.matches("[data-jour]")) tous("[type=checkbox]:not([data-jour])", e.target.closest("td")).forEach(x => { x.checked = e.target.checked; });
});
document.addEventListener("change", compter);
document.addEventListener("htmx:load", compter);
compter();

// Barre d'action en lot : cases `name=ids form=<barre>`, gardées d'une recherche ou d'une page à l'autre (le temps de l'onglet).
tous("form.lot-barre").forEach(barre => {
  const cle = `lot:${barre.id}`, boites = () => tous(`input[name=ids][form="${barre.id}"]`);
  if (barre.dataset.fait !== undefined) sessionStorage.removeItem(cle);
  const choix = new Set(JSON.parse(sessionStorage.getItem(cle) || "[]"));
  const montrer = () => {
    boites().forEach(c => { c.checked = choix.has(c.value); });
    const ici = new Set(boites().map(c => c.value)), ailleurs = [...choix].filter(v => !ici.has(v)).length;
    barre.querySelector("output").value = choix.size;
    const note = barre.querySelector(".lot-ailleurs");
    note.hidden = !ailleurs;
    note.textContent = `${note.dataset.texte} ${ailleurs}`;
    barre.hidden = !choix.size;
    sessionStorage.setItem(cle, JSON.stringify([...choix]));
    compter();
  };
  document.addEventListener("change", e => {
    if (e.target.name !== "ids" || e.target.form !== barre) return;
    choix[e.target.checked ? "add" : "delete"](e.target.value);
    montrer();
  });
  barre.querySelector("[data-vider]").addEventListener("click", () => { choix.clear(); montrer(); });
  // Les cochées qui ne sont plus à l'écran partent aussi.
  barre.addEventListener("formdata", e => {
    const envoyees = new Set(e.formData.getAll("ids"));
    choix.forEach(v => { if (!envoyees.has(v)) e.formData.append("ids", v); });
  });
  document.addEventListener("htmx:load", montrer);
  montrer();
});

// Agenda `form[data-garder]` : offices cochés gardés d'un mois ou d'un filtre à l'autre (le temps de l'onglet).
const gardes = () => new Set(JSON.parse(sessionStorage.getItem("agenda") || "[]"));
const garder = (relire, vider) => {
  const form = document.querySelector("form[data-garder]");
  if (!form) return;
  const choix = vider ? new Set() : gardes(), boites = tous("[name=o]", form);
  boites.forEach(c => {
    if (vider) c.checked = false;
    else if (relire && choix.has(c.value)) c.checked = true;
    choix[c.checked ? "add" : "delete"](c.value);
  });
  sessionStorage.setItem("agenda", JSON.stringify([...choix]));
  const ailleurs = choix.size - boites.filter(c => c.checked).length, note = form.querySelector("[data-ailleurs]");
  note.hidden = !ailleurs;
  note.querySelector("output").value = ailleurs;
  compter();
};
document.addEventListener("change", () => garder());
document.addEventListener("htmx:load", () => garder(true));
document.addEventListener("click", e => { if (e.target.closest("form[data-garder] [data-vider]")) { tous("form[data-garder] [data-jour]").forEach(c => { c.checked = false; }); garder(false, true); } });
// Les cochés qui ne sont plus à l'écran partent aussi.
document.addEventListener("formdata", e => {
  if (!e.target.matches("form[data-garder]")) return;
  const envoyes = new Set(e.formData.getAll("o"));
  gardes().forEach(v => { if (!envoyes.has(v)) e.formData.append("o", v); });
});
garder(true);

// Boutons à icône (`avec_icone`) : l'icône remplace le texte, seulement dans une rangée qui y gagne une ligne.
const serrer = () => {
  const rangees = [...document.querySelectorAll(":is(.outil, .actions):has(.icone)")];
  rangees.forEach(r => r.classList.remove("serre"));
  const hauteurs = rangees.map(r => r.offsetHeight);
  rangees.forEach(r => r.classList.add("serre"));
  // Liste `.compactes` sur téléphone : toujours en icônes, les boutons restent sur la ligne du nom.
  const petit = matchMedia("(max-width: 47.99rem)").matches;
  rangees.filter((r, n) => r.offsetHeight >= hauteurs[n] && !(petit && r.closest(".compactes"))).forEach(r => r.classList.remove("serre"));
  document.querySelectorAll(".b > .icone").forEach(i => { i.parentElement.title = i.closest(".serre") ? i.nextElementSibling.textContent : ""; });
};
// Fenêtre, menu réduit, bloc déplié, police chargée : tout change la taille de la page.
new ResizeObserver(() => requestAnimationFrame(serrer)).observe(document.querySelector("main"));
document.addEventListener("htmx:load", serrer);

// Firefox laisse taper des lettres dans un champ de nombre entier, et ne les refuse qu'à l'envoi.
document.addEventListener("beforeinput", e => {
  if (e.inputType === "insertText" && /\D/.test(e.data ?? "") && e.target.matches("[type=number][min]:not([step])")) e.preventDefault();
});

// Sommaire d'un recueil : un numéro mal saisi puis caché par un autre choix bloquerait l'envoi sans rien afficher.
document.addEventListener("change", e => {
  const numero = e.target.name === "nature" && e.target.form.elements.numero;
  if (numero && !numero.validity.valid) numero.value = "";
});

// Champ complété pendant la frappe : <input list="…">. Sa <datalist> sert telle quelle sans JavaScript ; ici, une vraie
// liste s'ouvre dès le clic. Accents, petits mots et terminaisons d'ordinaux ne comptent pas : « 2e lundi avent » suffit.
const VIDES = new Set("a au aux d de des du en et l la le les un une fete solennite memoire".split(" "));
const simplifier = t => t.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
const decouper = t => simplifier(t).replace(/\b(\d+)(?:ere|er|re|eme|e|nde|nd)\b/g, "$1").split(/[^\p{L}\p{N}]+/u).filter(m => m && !VIDES.has(m));
const ANNEE = /,?\s*\(?ann[ée]e\s+\S*$/i;
const completer = champ => {
  const source = document.getElementById(champ.getAttribute("list"));
  if (!source) return;
  const valeurs = [...source.options].map(o => ({ nom: o.value, mots: decouper(o.value) }));
  const cadre = document.createElement("div"), liste = document.createElement("ul");
  cadre.className = "suggere"; liste.id = `${champ.id}-liste`; liste.hidden = true;
  liste.setAttribute("role", "listbox"); liste.setAttribute("aria-label", champ.labels[0]?.textContent ?? "");
  champ.removeAttribute("list");
  for (const [nom, v] of Object.entries({ role: "combobox", autocomplete: "off", "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": liste.id })) champ.setAttribute(nom, v);
  champ.before(cadre); cadre.append(champ, liste);
  let choisi = -1;
  const fermer = () => { liste.hidden = true; champ.setAttribute("aria-expanded", "false"); champ.removeAttribute("aria-activedescendant"); choisi = -1; };
  const montrer = () => {
    const tape = champ.value.replace(ANNEE, ""), cherches = decouper(tape), debut = simplifier(tape.trim());
    const convient = v => cherches.every(c => v.mots.some(m => /^\d+$/.test(c) ? m === c : m.startsWith(c)));
    const trouves = valeurs.filter(convient).sort((a, b) => simplifier(b.nom).startsWith(debut) - simplifier(a.nom).startsWith(debut)).slice(0, 50);
    fermer();
    if (!trouves.length || trouves.length === 1 && trouves[0].nom === champ.value) return;
    liste.replaceChildren(...trouves.map((v, i) => {
      const li = document.createElement("li");
      li.id = `${liste.id}-${i}`; li.textContent = v.nom; li.setAttribute("role", "option"); li.setAttribute("aria-selected", "false");
      return li;
    }));
    liste.hidden = false; liste.scrollTop = 0; champ.setAttribute("aria-expanded", "true");
  };
  const prendre = li => {
    champ.value = li.textContent + (champ.value.match(ANNEE)?.[0] ?? "");
    fermer();
    champ.dispatchEvent(new Event("change", { bubbles: true }));
  };
  champ.addEventListener("input", montrer);
  champ.addEventListener("click", () => { if (liste.hidden) montrer(); });
  champ.addEventListener("focus", montrer);
  champ.addEventListener("blur", fermer);
  liste.addEventListener("pointerdown", e => e.preventDefault()); // garde le champ actif, donc la liste ouverte
  liste.addEventListener("click", e => { const li = e.target.closest("li"); if (li) prendre(li); });
  champ.addEventListener("keydown", e => {
    if (e.key === "Escape" && !liste.hidden) { e.preventDefault(); e.stopPropagation(); fermer(); }
    if (e.key === "Enter" && choisi >= 0) { e.preventDefault(); e.stopPropagation(); prendre(liste.children[choisi]); }
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    if (liste.hidden) montrer();
    if (liste.hidden) return;
    const n = liste.children.length;
    liste.children[choisi]?.setAttribute("aria-selected", "false");
    choisi = e.key === "ArrowDown" ? (choisi + 1) % n : (choisi <= 0 ? n : choisi) - 1;
    const li = liste.children[choisi];
    li.setAttribute("aria-selected", "true"); li.scrollIntoView({ block: "nearest" });
    champ.setAttribute("aria-activedescendant", li.id);
  });
};
const completerTout = racine => [...racine.querySelectorAll("input[list]")].forEach(completer);
completerTout(document);
document.addEventListener("htmx:load", e => completerTout(e.target));

// <button data-copier="#liste"> : copie le texte des <code> de la liste, un par ligne. Sans navigator.clipboard (page en http),
// repli par une zone de texte sélectionnée. L'annonce va dans #copie (role=status).
document.addEventListener("click", async e => {
  const bouton = e.target.closest("[data-copier]");
  if (!bouton) return;
  const texte = tous("code", document.querySelector(bouton.dataset.copier)).map(c => c.textContent).join("\n");
  let fait = false;
  try { await navigator.clipboard.writeText(texte); fait = true; } catch {
    const zone = Object.assign(document.createElement("textarea"), { value: texte });
    zone.setAttribute("aria-hidden", "true"); zone.style.position = "fixed"; zone.style.opacity = "0";
    document.body.append(zone); zone.select();
    try { fait = document.execCommand("copy"); } catch {}
    zone.remove(); bouton.focus();
  }
  document.getElementById("copie").textContent = fait ? bouton.dataset.fait : bouton.dataset.echec;
});
}

// Aperçu des e-mails : l'iframe n'apparaît qu'au premier clic, puis prend le focus quand le rendu arrive (lecture d'écran).
document.addEventListener("click", e => document.querySelector(`iframe.apercu[name="${e.target.closest("button[formtarget]")?.formTarget}"]`)?.removeAttribute("hidden"));
document.addEventListener("load", e => { if (e.target.matches?.("iframe.apercu") && !e.target.hidden) e.target.focus(); }, true);

// Nouvelles notifications sans recharger la page : un sondage léger toutes les 30 s, seulement onglet visible ; le bandeau disparaît après 5 s.
{
  const bandeau = document.getElementById("nouvelle-notification");
  let masquer;
  const sonder = async () => {
    if (document.hidden) return;
    const reponse = await fetch(`${bandeau.dataset.url}?after=${bandeau.dataset.derniere}`, { headers: { Accept: "application/json" } }).catch(() => null);
    const donnees = reponse?.ok ? await reponse.json().catch(() => null) : null;
    if (!donnees?.n) return;
    bandeau.dataset.derniere = donnees.pk;
    bandeau.textContent = `${bandeau.dataset.modele} ${donnees.texte}`;
    bandeau.hidden = false;
    clearTimeout(masquer);
    masquer = setTimeout(() => { bandeau.hidden = true; }, 5000);
  };
  if (bandeau) setInterval(sonder, 30000);
}

// Choix de langues : la recherche filtre la liste pendant la frappe, le résumé suit les cases cochées.
document.querySelectorAll(".langues").forEach(l => {
  const sans = t => t.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const cases = [...l.querySelectorAll(".pilule")];
  const resume = l.querySelector("[data-resume]");
  const chercher = l.querySelector("[data-filtre]");
  chercher.addEventListener("input", () => cases.forEach(c => { c.hidden = !sans(c.textContent).includes(sans(chercher.value.trim())); }));
  chercher.addEventListener("keydown", e => { if (e.key === "Enter") e.preventDefault(); });
  // Le résumé ne rappelle que les langues cochées dans la partie repliée : les autres se voient déjà.
  const resumer = () => {
    resume.textContent = cases.filter(c => c.closest("details") && c.querySelector("input").checked).map(c => c.textContent.trim()).join(", ");
  };
  l.addEventListener("change", resumer);
  resumer();
});

// Titre d'un chant : pré-coche le moment qu'il laisse deviner (data-devine : mot -> moment), tant que rien d'autre n'est coché.
document.addEventListener("input", e => {
  const t = e.target;
  if (!t.dataset?.devine) return;
  const sans = x => x.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const cases = [...t.form.querySelectorAll('input[name$="moments"]')];
  cases.filter(c => c.dataset.auto).forEach(c => { c.checked = false; delete c.dataset.auto; });
  if (cases.some(c => c.checked)) return;
  const titre = sans(t.value);
  const pk = Object.entries(JSON.parse(t.dataset.devine)).find(([mot]) => titre.includes(mot))?.[1];
  const c = cases.find(c => c.value == pk);
  if (c) { c.checked = true; c.dataset.auto = "1"; }
});
document.addEventListener("change", e => { if (e.target.dataset?.auto) delete e.target.dataset.auto; });

// Annuaire : la recherche masque les lignes pendant la frappe ; « Tous » décoche les types, un type décoche « Tous ».
document.querySelectorAll("[data-annuaire]").forEach(f => {
  const sans = t => t.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const champ = f.querySelector("[data-filtre-liste]"), tous = f.querySelector("[data-tous]");
  const types = [...f.querySelectorAll('input[name="types"]')];
  const filtrer = () => document.querySelectorAll("[data-liste] > li").forEach(li => { li.hidden = !sans(champ.value).split(/\s+/).every(m => sans(li.textContent).includes(m)); });
  champ.addEventListener("input", filtrer);
  tous.addEventListener("change", () => { types.forEach(c => { c.checked = false; }); tous.checked = true; f.requestSubmit(); });
  types.forEach(c => c.addEventListener("change", () => { tous.checked = !types.some(t => t.checked); f.requestSubmit(); }));
});

// Réglage trouvé par la recherche : déplie ce qui le cache et y place le clavier.
const vise = location.hash.startsWith("#id_") && document.getElementById(location.hash.slice(1));
if (vise) {
  for (let d = vise.closest("details"); d; d = d.parentElement.closest("details")) d.open = true;
  (vise.matches("input, select, textarea") ? vise : vise.querySelector("input"))?.focus();
  vise.scrollIntoView({ block: "center" });
}

// data-imprimer : ouvre la boîte d'impression. data-menu : réduit ou agrandit le menu (état gardé dans un cookie, sauf data-menu="page" : la page le replie d'office).
document.addEventListener("click", e => {
  if (e.target.closest("[data-imprimer]")) print();
  const bouton = e.target.closest("[data-menu]");
  if (!bouton) return;
  const r = document.body.classList.toggle("replie");
  bouton.setAttribute("aria-expanded", !r);
  if (!bouton.dataset.menu) document.cookie = "menu=" + (r ? "replie" : "") + ";path=/;max-age=31536000;samesite=lax";
});

// data-selection : sélectionne tout le texte du champ à la prise de focus (liens et adresses à copier).
document.addEventListener("focusin", e => { if (e.target.matches?.("[data-selection]")) e.target.select(); });

// data-teinte : la liste prend la couleur de l'option choisie.
document.addEventListener("change", e => { if (e.target.matches?.("select[data-teinte]")) e.target.style.cssText = e.target.selectedOptions[0].style.cssText; });

// Pastilles de couleur : signale celle que le champ contient, et par qui elle est déjà prise.
// Fonctions incluses : une fonction incluse dans une autre déjà cochée est signalée, inutile de la cocher.
// Déclaration `function` : `ouvrir` l'appelle avant cette ligne.
function marquer() {
  document.querySelectorAll(".couleur").forEach(bloc => {
    const champ = bloc.querySelector("input"), pastilles = [...bloc.querySelectorAll(".pastilles button")], note = bloc.querySelector("p");
    pastilles.forEach(p => p.setAttribute("aria-pressed", p.value === champ.value));
    const prise = pastilles.find(p => p.value === champ.value)?.dataset.prise;
    note.hidden = !prise;
    if (prise) note.textContent = `${bloc.dataset.priseTexte} ${prise}.`;
  });
  document.querySelectorAll("[data-inclus-titre]").forEach(bloc => {
    const cases = [...bloc.querySelectorAll("input")], incluses = new Set();
    const suivre = c => (c?.dataset.inclut ?? "").split(" ").filter(Boolean).forEach(pk => {
      if (incluses.has(pk)) return;
      incluses.add(pk);
      suivre(cases.find(x => x.value === pk));
    });
    cases.filter(c => c.checked).forEach(suivre);
    cases.forEach(c => {
      const inclus = !c.checked && incluses.has(c.value);
      c.parentElement.classList.toggle("inclus", inclus);
      c.parentElement.title = inclus ? bloc.dataset.inclusTitre : "";
    });
  });
}
// Une pastille remplit seulement le champ.
document.addEventListener("click", e => {
  const pastille = e.target.closest(".couleur .pastilles button");
  if (!pastille) return;
  pastille.closest(".couleur").querySelector("input").value = pastille.value;
  marquer();
});
document.addEventListener("input", marquer);
document.addEventListener("change", marquer);
document.addEventListener("htmx:load", marquer);
marquer();
