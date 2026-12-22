// Lecteur de codes-barres en mode clavier : il « tape » le code très vite, puis Entrée.
// On reconnaît cette rafale où que soit le curseur, pour qu'un scan n'écrive jamais dans une
// case de quantité. Sur Stock, Scanner et Ventes, il ouvre la fiche de l'article ; sur Panier, il l'ajoute.
(function () {
  var rafale = "", dernier = 0, champ = null, valeurAvant = "";
  var ECART = 70; // ms entre deux caractères : bien plus rapide qu'une frappe humaine

  function zero() { rafale = ""; champ = null; }

  document.addEventListener("keydown", function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var maintenant = e.timeStamp;
    if (maintenant - dernier > ECART) zero();
    if (e.key.length === 1) {
      if (!rafale) {
        champ = e.target;
        valeurAvant = "value" in e.target ? e.target.value : "";
      }
      rafale += e.key;
      dernier = maintenant;
      return;
    }
    if (e.key !== "Enter") return;
    var cible = e.target;
    if (cible.hasAttribute && cible.hasAttribute("data-code")) {
      // Case prévue pour un code : on passe à la suivante au lieu d'envoyer le formulaire.
      var cases = Array.prototype.slice.call(document.querySelectorAll("input[data-code]"));
      if (cases.length > 1) {
        e.preventDefault();
        var suivante = cases[cases.indexOf(cible) + 1];
        if (suivante) suivante.focus(); else cible.blur();
      }
      zero();
      return;
    }
    if (rafale.length < 8) { zero(); return; }
    e.preventDefault();
    var code = rafale;
    if (champ && "value" in champ && champ.tagName === "INPUT") champ.value = valeurAvant;
    zero();
    var ajout = document.querySelector("form[data-ajout]");
    if (ajout) {  // écran Panier : l'article scanné est ajouté aussitôt
      ajout.elements.code.value = code;
      ajout.submit();
      return;
    }
    var page = document.body.getAttribute("data-scan");
    if (page) window.location.href = page + "?q=" + encodeURIComponent(code);
  }, true);
})();
