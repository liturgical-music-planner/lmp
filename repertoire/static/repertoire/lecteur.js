// Lecteur de PDF : dans une fenêtre pour un lien [data-lecteur], ou dans la page pour un cadre [data-pdf].
// Sans JavaScript, le lien ouvre le PDF dans le navigateur.
const ici = nom => new URL(`./pdfjs/${nom}`, import.meta.url).href;
const ZOOM = [0.5, 4], PIXELS_MAX = 16e6; // au-delà, un téléphone refuse de dessiner
let pdfjs, atelier;
const pret = async () => {
  pdfjs ??= await import(ici("pdf.min.mjs"));
  pdfjs.GlobalWorkerOptions.workerSrc = ici("pdf.worker.min.mjs");
  atelier ??= new pdfjs.PDFWorker(); // un seul pour toutes les pages
};
const lire = url => pdfjs.getDocument({
  url, worker: atelier, disableAutoFetch: true, disableStream: true, rangeChunkSize: 262144,
  wasmUrl: ici("wasm/"), iccUrl: ici("iccs/"), cMapUrl: ici("cmaps/"), standardFontDataUrl: ici("standard_fonts/"),
});

// `nombre` : nombre de pages, quand le serveur sait les donner une à une (`?page=`). Sinon, le PDF se lit en entier.
function ouvrir(cadre, url, nombre) {
  const zone = cadre.querySelector(".feuilles"), etat = cadre.querySelector("[data-etat]");
  const champ = cadre.querySelector("[data-page]"), total = cadre.querySelector("[data-total]");
  const memoire = cadre.dataset.pdf && `lecteur:${url}`; // dans la page : y revenir après chaque enregistrement
  const arret = new AbortController(), ecouter = { signal: arret.signal };
  let chargement, feuilles = [], zoom = 1, vues, taille, minuteur, mesure = false;

  const fermer = () => {
    arret.abort(); vues?.disconnect(); taille?.disconnect(); clearTimeout(minuteur);
    feuilles.forEach(effacer); feuilles = [];
    zone.replaceChildren(); chargement?.destroy();
  };
  const effacer = f => { f.demande = null; f.tache?.cancel(); f.charge?.destroy(); f.charge = null; f.el.replaceChildren(); };
  const courante = () => {
    const milieu = zone.scrollTop + zone.clientHeight / 2;
    return (feuilles.findLast(f => f.el.offsetTop <= milieu) ?? feuilles[0])?.n ?? 1;
  };
  const aller = n => { zone.scrollTop = feuilles[Math.min(Math.max(n, 1), feuilles.length) - 1].el.offsetTop - 8; };
  const agrandir = facteur => {
    zoom = Math.min(Math.max(zoom * facteur, ZOOM[0]), ZOOM[1]);
    const x = (zone.scrollLeft + zone.clientWidth / 2) / zone.scrollWidth, y = (zone.scrollTop + zone.clientHeight / 2) / zone.scrollHeight;
    zone.style.setProperty("--zoom", zoom);
    zone.scrollLeft = x * zone.scrollWidth - zone.clientWidth / 2;
    zone.scrollTop = y * zone.scrollHeight - zone.clientHeight / 2;
    redessiner();
  };
  const redessiner = () => { clearTimeout(minuteur); minuteur = setTimeout(() => feuilles.filter(f => f.proche).forEach(dessiner), 150); };

  async function dessiner(f) {
    const demande = f.demande = {}; // une demande plus récente remplace celle-ci
    try {
      if (nombre) f.charge ??= lire(`${url}?page=${f.n}`);
      const page = await (nombre ? (await f.charge.promise).getPage(1) : f.doc.getPage(f.n));
      if (f.demande !== demande) return;
      const vue = page.getViewport({ scale: 1 }), forme = `${vue.width} / ${vue.height}`;
      if (nombre && !mesure) { // la première arrivée donne leur forme aux pages encore inconnues
        mesure = true;
        const n = courante();
        feuilles.forEach(x => { x.el.style.aspectRatio = forme; });
        aller(n);
      }
      f.el.style.aspectRatio = forme;
      let echelle = f.el.clientWidth * Math.min(devicePixelRatio || 1, 2) / vue.width;
      echelle = Math.min(echelle, Math.sqrt(PIXELS_MAX / (vue.width * vue.height)));
      const viewport = page.getViewport({ scale: echelle }), canvas = document.createElement("canvas");
      canvas.width = viewport.width; canvas.height = viewport.height;
      f.tache?.cancel();
      f.tache = page.render({ canvas, viewport });
      await f.tache.promise;
      if (f.demande === demande) f.el.replaceChildren(canvas);
    } catch (e) {
      if (f.demande === demande) { f.charge = null; f.el.textContent = cadre.dataset.illisible; console.error(e); }
    }
  }

  // Les boutons agissent dès maintenant : fermer doit marcher pendant le chargement.
  cadre.addEventListener("click", e => {
    const bouton = e.target.closest("button");
    if (!bouton || !feuilles.length) return;
    if (bouton.dataset.zoom) agrandir(+bouton.dataset.zoom);
    if (bouton.dataset.remplir) {
      const cible = document.getElementById(bouton.dataset.remplir);
      cible.value = courante();
      cible.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }, ecouter);
  champ.addEventListener("change", () => { if (feuilles.length) aller(+champ.value || 1); }, ecouter);
  zone.addEventListener("scroll", () => {
    if (!feuilles.length) return;
    const n = courante();
    if (document.activeElement !== champ) champ.value = n;
    if (memoire) sessionStorage.setItem(memoire, n);
  }, ecouter);
  champ.addEventListener("blur", () => { champ.value = courante(); }, ecouter);

  zone.style.setProperty("--zoom", zoom);
  champ.value = 1; total.textContent = "–"; etat.textContent = cadre.dataset.attente; etat.hidden = false;
  (async () => {
    await pret();
    if (arret.signal.aborted) return;
    let doc, vue = { width: 595, height: 842 };
    if (!nombre) {
      chargement = lire(url);
      doc = await chargement.promise;
      vue = (await doc.getPage(1)).getViewport({ scale: 1 });
      if (arret.signal.aborted) return;
    }
    etat.hidden = true;
    total.textContent = champ.max = nombre || doc.numPages;
    vues = new IntersectionObserver(entrees => entrees.forEach(({ target, isIntersecting }) => {
      const f = feuilles[target.dataset.n - 1];
      if (!f || f.proche === isIntersecting) return;
      f.proche = isIntersecting;
      isIntersecting ? dessiner(f) : effacer(f); // hors de vue, une page rend sa mémoire
    }), { root: zone, rootMargin: "100% 0px" });
    feuilles = Array.from({ length: nombre || doc.numPages }, (_, i) => {
      const el = document.createElement("div");
      el.className = "feuille"; el.dataset.n = i + 1;
      el.setAttribute("role", "img"); el.setAttribute("aria-label", `${cadre.dataset.nomPage} ${i + 1}`);
      el.style.aspectRatio = `${vue.width} / ${vue.height}`;
      return { n: i + 1, doc, el, proche: false };
    });
    zone.replaceChildren(...feuilles.map(f => f.el));
    if (memoire) aller(+sessionStorage.getItem(memoire) || 1);
    feuilles.forEach(f => vues.observe(f.el));
    let largeur = zone.clientWidth;
    taille = new ResizeObserver(() => { if (zone.clientWidth !== largeur) { largeur = zone.clientWidth; redessiner(); } });
    taille.observe(zone);
  })().catch(e => {
    if (arret.signal.aborted) return;
    console.error(e);
    const lien = document.createElement("a");
    lien.href = url; lien.target = "_blank"; lien.textContent = cadre.dataset.autrement;
    etat.replaceChildren(`${cadre.dataset.echec} `, lien);
  });
  return fermer;
}

document.querySelectorAll("[data-pdf]").forEach(cadre => ouvrir(cadre, cadre.dataset.pdf, +cadre.dataset.pages));

// Après un ajout au sommaire, les flèches font de nouveau défiler le PDF.
document.addEventListener("htmx:afterSettle", e => {
  if (e.target.id === "ajout" && !document.querySelector("#ajout .errorlist")) document.querySelector("[data-pdf] .feuilles")?.focus({ preventScroll: true });
});

const fenetre = document.getElementById("lecteur");
let fermer;
document.addEventListener("click", e => {
  const lien = e.target.closest("a[data-lecteur]");
  if (!lien || e.ctrlKey || e.metaKey || e.shiftKey) return;
  e.preventDefault();
  fenetre.querySelector("h2").textContent = lien.dataset.lecteur;
  fenetre.querySelector("[download]").href = `${lien.href}?download`;
  const fiche = fenetre.querySelector("[data-fiche]");
  fiche.hidden = !lien.dataset.fiche;
  if (lien.dataset.fiche) fiche.querySelector("a").href = lien.dataset.fiche;
  fenetre.showModal();
  fenetre.querySelector(".feuilles").focus(); // les flèches font défiler aussitôt
  fermer = ouvrir(fenetre, lien.href, +lien.dataset.pages);
});
fenetre?.addEventListener("click", e => { if (e.target === fenetre || e.target.closest("[data-fermer]")) fenetre.close(); });
fenetre?.addEventListener("close", () => fermer?.());
