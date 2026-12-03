/* Weiches Scrollen (Lenis) – nur fuer oeffentliche Seiten, die es ausdruecklich einbinden
   (derzeit die Terminbuchung, public_booking/_base.html). Interne Bereiche laden diese Datei nicht.

   Grundsaetze:
   - Genau eine Instanz (window.ZentriqScroll), auch wenn die Datei doppelt geladen wird.
   - Nur bei Maus/Touchpad (hover + feiner Zeiger). Touchscreens behalten das native Scrollen –
     das ist dort ohnehin am fluessigsten und entspricht dem Lenis-Standard (syncTouch: false).
   - "Bewegung reduzieren" (System): kein Lenis, Sprungziele ohne Animation. Wird die Einstellung
     waehrend des Besuchs geaendert, wird Lenis sofort abgebaut bzw. gestartet.
   - Animationsschleife nur waehrend einer weichen Bewegung; im Ruhezustand laeuft kein
     requestAnimationFrame (kein Dauerlauf, kein Akkuverbrauch).
   - Verschachtelte Scrollflaechen (Seitenleiste, Textfelder) scrollen nativ, sobald sie selbst
     ueberlaufen; ohne Ueberlauf scrollt die Seite weich weiter.
   - Ankerlinks, Tastatur (Pfeile, Bild auf/ab, Leertaste, Tab-Fokus) und Zurueck-Navigation
     bleiben nativ; Lenis uebernimmt danach die tatsaechliche Position. */
(function () {
  "use strict";
  if (window.ZentriqScroll) return;

  var reduceQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
  var pointerQuery = window.matchMedia("(hover: hover) and (pointer: fine)");
  var NESTED = "textarea, select, [data-scroll-nested]";
  var lenis = null, rafId = 0;

  function tick(time) {
    rafId = 0;
    if (!lenis) return;
    lenis.raf(time);
    if (lenis.isScrolling === "smooth") rafId = requestAnimationFrame(tick);
  }
  function wake() {
    if (!lenis || rafId) return;
    // Nach einer Pause keinen grossen Zeitsprung aufholen: Zeitbasis neu setzen (Delta 0),
    // der naechste Frame laeuft dann mit der echten Framezeit weiter.
    lenis.time = 0;
    lenis.raf(performance.now());
    rafId = requestAnimationFrame(tick);
  }

  function nestedScrolls(node) {
    // Nur eigene Scrollflaechen mit echtem Ueberlauf; liest nur bereits berechnete Groessen.
    return node.matches(NESTED) && node.scrollHeight > node.clientHeight + 1;
  }

  function start() {
    if (lenis || typeof window.Lenis !== "function") return;
    lenis = new window.Lenis({
      autoRaf: false,               // eigene, bedarfsgesteuerte Schleife (siehe tick/wake)
      anchors: true,                // #Anker weich anfahren, Fokus bleibt nativ
      stopInertiaOnNavigate: true,  // Klick auf einen Link: kein Nachgleiten in die neue Seite
      prevent: nestedScrolls,
      lerp: 0.1,
      wheelMultiplier: 1,
    });
    var scrollTo = lenis.scrollTo.bind(lenis);
    lenis.scrollTo = function (target, options) { scrollTo(target, options); wake(); };
    lenis.on("virtual-scroll", wake);
    document.documentElement.classList.add("zq-smooth");
  }
  function stop() {
    if (!lenis) return;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = 0;
    lenis.destroy();
    lenis = null;
    document.documentElement.classList.remove("zq-smooth");
  }
  function update() { if (!reduceQuery.matches && pointerQuery.matches) start(); else stop(); }

  function listen(query) {
    if (query.addEventListener) query.addEventListener("change", update);
    else if (query.addListener) query.addListener(update);
  }
  listen(reduceQuery); listen(pointerQuery);

  // Zurueck/Vor aus dem Seitencache: gespeicherte Position uebernehmen, kein Nachgleiten.
  window.addEventListener("pageshow", function (e) {
    if (e.persisted && lenis) { lenis.resize(); lenis.scrollTo(window.scrollY, {immediate: true, force: true}); }
  });

  /* Gemeinsame Sprungfunktion fuer Seitenskripte statt element.scrollIntoView({behavior: "smooth"}):
     weich ueber Lenis, ohne Lenis nativ – und bei "Bewegung reduzieren" immer sofort. */
  function scrollToElement(el, opts) {
    if (!el) return;
    opts = opts || {};
    var block = opts.block || "start";
    if (lenis) {
      var rect = el.getBoundingClientRect(), vh = window.innerHeight;
      if (block === "nearest" && rect.top >= 0 && rect.bottom <= vh) return;
      // offset = Abstand der Elementoberkante vom oberen Fensterrand (negativ = weiter unten)
      var fitsBelow = block === "nearest" && rect.top >= 0 && rect.height < vh - 32;
      var offset = block === "center" ? -Math.max(16, (vh - rect.height) / 2)
        : fitsBelow ? -(vh - rect.height - 16)
        : -16;
      lenis.scrollTo(el, {offset: offset});
      return;
    }
    el.scrollIntoView({behavior: reduceQuery.matches ? "auto" : "smooth", block: block});
  }

  window.ZentriqScroll = {
    get instance() { return lenis; },
    scrollTo: scrollToElement,
  };
  update();
})();
