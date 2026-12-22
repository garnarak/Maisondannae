// Lecture d'un code-barres avec l'appareil photo du téléphone. Safari (iPhone) n'a pas de lecteur
// intégré : le décodeur ZXing est chargé au premier usage. L'image est analysée sur le téléphone ;
// rien n'est enregistré ni envoyé.
(function () {
  var moi = document.currentScript, boutons = document.querySelectorAll("[data-camera]");
  if (!boutons.length) return;
  var ecran = document.getElementById("camera"), video = ecran.querySelector("video");
  var info = ecran.querySelector("[data-info]"), fermer = ecran.querySelector("[data-fermer]");
  var toile = document.createElement("canvas"), dessin = toile.getContext("2d", { willReadFrequently: true });
  var AIDE = "Placez le code-barres dans le cadre, à environ 20 cm. Reculez un peu si l'image est floue.";
  var FORMATS = ["EAN13", "EAN8", "UPCA", "UPCE", "Code128", "Code39"];
  var flux = null, session = 0, cible = null, decodeur = null;

  function charger() {
    if (!decodeur) {
      decodeur = new Promise(function (ok, erreur) {
        var s = document.createElement("script");
        s.src = moi.dataset.zxing;
        s.onload = ok;
        s.onerror = erreur;
        document.head.appendChild(s);
      }).then(function () {
        return ZXingWASM.prepareZXingModule({
          overrides: { locateFile: function () { return moi.dataset.wasm; } }, fireImmediately: true
        });
      });
      decodeur.catch(function () { decodeur = null; });  // réseau coupé : on pourra réessayer
    }
    return decodeur;
  }

  function arreter() {
    session++;
    if (flux) flux.getTracks().forEach(function (t) { t.stop(); });
    flux = null;
    video.srcObject = null;
    if (ecran.open) ecran.close();
  }

  function message(e) {
    if (e && e.name === "NotAllowedError")
      return "L'appareil photo n'est pas autorisé. Sur l'iPhone : Réglages › Apps › Safari › Appareil photo, choisissez « Autoriser », puis rechargez la page.";
    if (e && (e.name === "NotFoundError" || e.name === "OverconstrainedError"))
      return "Aucun appareil photo trouvé sur cet appareil.";
    if (e && e.name === "NotReadableError")
      return "L'appareil photo est utilisé par une autre application. Fermez-la, puis réessayez.";
    return "La lecture n'a pas pu démarrer. Vérifiez la connexion, puis réessayez.";
  }

  function trouve(code) {
    var champ = cible;
    arreter();
    if (champ) {
      champ.value = code;
      if (champ.form.hasAttribute("data-ajout")) champ.form.submit(); else champ.focus();
    } else {
      window.location.href = moi.dataset.scanner + "?q=" + encodeURIComponent(code);
    }
  }

  async function lire(numero) {
    // Deux lectures identiques de suite : évite d'ouvrir un autre article sur une image floue.
    var precedent = "";
    while (numero === session) {
      if (video.readyState >= 2 && video.videoWidth) {
        // Zone visible au centre de l'image, un peu plus grande que le cadre.
        var l = Math.round(video.videoWidth * 0.9), h = Math.round(video.videoHeight * 0.5);
        var k = Math.min(1, 1280 / l);
        toile.width = Math.round(l * k);
        toile.height = Math.round(h * k);
        dessin.drawImage(video, (video.videoWidth - l) / 2, (video.videoHeight - h) / 2, l, h, 0, 0, toile.width, toile.height);
        var lus = await ZXingWASM.readBarcodes(dessin.getImageData(0, 0, toile.width, toile.height),
          { formats: FORMATS, tryHarder: true, maxNumberOfSymbols: 2 });
        if (numero !== session) return;
        lus = lus.filter(function (r) { return r.isValid && r.text; });
        if (lus.length > 1) {
          info.textContent = "Plusieurs codes visibles : rapprochez-vous d'un seul.";
          precedent = "";
        } else if (lus.length) {
          if (lus[0].text === precedent) return trouve(precedent);
          precedent = lus[0].text;
        }
      }
      await new Promise(function (suite) { setTimeout(suite, 80); });
    }
  }

  async function ouvrir(bouton) {
    arreter();
    var numero = session;
    cible = bouton.dataset.camera ? document.getElementById(bouton.dataset.camera) : null;
    info.textContent = "Ouverture de l'appareil photo…";
    ecran.showModal();
    try {
      if (!navigator.mediaDevices) throw { name: "NotFoundError" };
      var chargement = charger();
      chargement.catch(function () {});
      var f = await navigator.mediaDevices.getUserMedia({
        audio: false, video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } }
      });
      if (numero !== session) { f.getTracks().forEach(function (t) { t.stop(); }); return; }
      flux = f;
      video.srcObject = f;
      await video.play();
      await chargement;
      if (numero !== session) return;
      info.textContent = AIDE;
      await lire(numero);
    } catch (e) {
      if (numero !== session) return;
      if (flux) flux.getTracks().forEach(function (t) { t.stop(); });
      flux = null;
      info.textContent = message(e);
    }
  }

  boutons.forEach(function (b) { b.addEventListener("click", function () { ouvrir(b); }); });
  fermer.addEventListener("click", arreter);
  ecran.addEventListener("cancel", function (e) { e.preventDefault(); arreter(); });
  window.addEventListener("pagehide", arreter);
  document.addEventListener("visibilitychange", function () { if (document.hidden && ecran.open) arreter(); });
})();
