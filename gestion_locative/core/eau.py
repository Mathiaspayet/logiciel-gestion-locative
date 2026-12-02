"""
Eau au compteur réel : le prix du m³ vient des factures, pas d'un prix fixé à la main.

Principe (clé de répartition au mode « consommation », ex. « Eau ») :

- Chaque facture d'eau est une dépense de cette clé qui porte sa période
  (date_debut, date_fin, bornes comprises), son montant TTC total (abonnement
  compris) et ses m³ au compteur général (volume_m3). Elle est étalée jour par
  jour : chaque jour de sa période reçoit volume ÷ jours et montant ÷ jours.
- Prix réel du m³ sur une période = somme des montants ÷ somme des m³ des jours
  couverts par une facture. L'abonnement est donc payé au prorata de la
  consommation.
- Les sous-compteurs des locaux sont les relevés (modèle Consommation), pris à
  des dates quelconques : entre deux relevés, la consommation est étalée jour
  par jour (un relevé du jour J compte la consommation jusqu'au jour J
  inclus). Avant le premier relevé ou après le dernier, elle est estimée au
  rythme du relevé le plus proche, et signalée.
- Le reste = compteur général - sous-compteurs, chaque jour couvert par une
  facture : un local sans compteur, les parties communes, d'éventuelles fuites.
  Il est facturé au « local qui paie le reste » de la clé.

Tout est calculé jour par jour : les factures et les relevés n'ont pas besoin
de tomber aux mêmes dates.
"""
import datetime
import math
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

ZERO = Fraction(0)
CENTIME = Decimal('0.01')
MILLIONIEME = Decimal('0.000001')
UN_JOUR = datetime.timedelta(days=1)


def _decimal(valeur, pas=CENTIME):
    """Fraction exacte -> Decimal arrondi au pas (demi vers le haut en valeur absolue).

    Tous les calculs de ce module se font en fractions exactes : le seul arrondi
    est celui-ci, à la toute fin (montants au centime, prix à 4 décimales)."""
    valeur = Fraction(valeur)
    signe = -1 if valeur < 0 else 1
    par_unite = int(1 / Fraction(pas))
    return Decimal(signe * math.floor(abs(valeur) * par_unite + Fraction(1, 2))) * pas


def _jours(debut, fin):
    jour = debut
    while jour <= fin:
        yield jour
        jour += UN_JOUR


def _plages(jours):
    """[(du, au)] des suites de jours consécutifs."""
    plages = []
    for jour in sorted(jours):
        if plages and jour == plages[-1][1] + UN_JOUR:
            plages[-1][1] = jour
        else:
            plages.append([jour, jour])
    return [tuple(p) for p in plages]


def factures(cle):
    """Factures d'eau de la clé (dépenses avec leurs m³)."""
    return cle.depenses.filter(volume_m3__isnull=False, date_debut__isnull=False,
                               date_fin__isnull=False).order_by('date_debut', 'pk')


def utilise_le_compteur_reel(cle):
    """La clé est valorisée au prix réel (au moins une facture porte ses m³)."""
    return cle.mode_repartition == 'CONSOMMATION' and factures(cle).exists()


def _intervalles(releves):
    """Relevés d'un local -> [(premier jour, dernier jour, m³ par jour)] et relevés sans début.

    Un relevé couvre (date de début, date du relevé] ; sans date de début, il
    prend la suite du relevé précédent. Un écart d'index entre deux relevés qui
    ne se suivent pas devient un intervalle de plus. Un index qui baisse
    (compteur changé) ne crée rien. Le tout premier relevé, s'il n'a pas de date
    de début, ne peut pas être étalé : il est renvoyé à part.
    """
    resultat, sans_debut, precedent = [], [], None  # precedent = (date, index) du dernier relevé
    for releve in releves:
        if releve.date_debut:
            depart, index_depart = releve.date_debut, releve.index_debut
            if precedent and depart > precedent[0] and index_depart >= precedent[1]:
                resultat.append((precedent[0], depart, index_depart - precedent[1]))
        elif precedent:
            depart, index_depart = precedent[0], releve.index_debut
        else:
            sans_debut.append(releve)
            precedent = (releve.date_releve, releve.index_fin)
            continue
        quantite = releve.index_fin - index_depart
        if quantite >= 0:
            resultat.append((depart, releve.date_releve, quantite))
        precedent = (releve.date_releve, releve.index_fin)
    # (date de l'index de départ, date du relevé, m³) -> jours couverts (départ exclu)
    intervalles = []
    for depart, arrivee, quantite in resultat:
        premier = depart + UN_JOUR if arrivee > depart else arrivee
        nombre = (arrivee - premier).days + 1
        intervalles.append((premier, arrivee, Fraction(quantite) / nombre))
    return sorted(intervalles), sans_debut


class CalculEau:
    """Eau d'une clé sur une période : prix réel, m³ de chaque local, reste.

    Les valeurs publiques sont des Decimal (m³ au millionième, montants au centime) ;
    les calculs internes (_general, _cout, _par_local, _reste, _prix) sont des
    fractions exactes."""

    def __init__(self, cle, debut, fin, hors_taxe=False):
        """hors_taxe=True : prix du m³ hors taxe (bail soumis à la TVA, dont le propriétaire
        récupère la TVA des factures d'eau)."""
        from .models import Consommation

        self.cle, self.debut, self.fin, self.hors_taxe = cle, debut, fin, hors_taxe
        self.alertes = []

        # 1. Factures étalées jour par jour (jours de la période seulement)
        self._general, self._cout = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
        self.factures = []
        for depense in factures(cle).filter(date_debut__lte=fin, date_fin__gte=debut):
            nombre = (depense.date_fin - depense.date_debut).days + 1
            montant = depense.montant_ht if hors_taxe else depense.montant
            par_jour_m3 = Fraction(depense.volume_m3) / nombre
            par_jour_euros = Fraction(montant) / nombre
            jours = list(_jours(max(depense.date_debut, debut), min(depense.date_fin, fin)))
            for jour in jours:
                self._general[jour] += par_jour_m3
                self._cout[jour] += par_jour_euros
            self.factures.append({
                'depense': depense, 'm3': depense.volume_m3, 'montant': montant,
                'prix_m3': _decimal(Fraction(montant) / Fraction(depense.volume_m3), Decimal('0.0001')),
                'jours_dans_periode': len(jours),
                'm3_dans_periode': _decimal(par_jour_m3 * len(jours)),
            })
        sans_volume = cle.depenses.filter(volume_m3__isnull=True, date__range=(debut, fin))
        if sans_volume:
            self.alertes.append(
                f"{len(sans_volume)} facture(s) de « {cle.nom} » sans m³ (ou sans période) sur la période : "
                "elles ne sont comptées nulle part. Compléter leur volume et leur période.")
        volume, cout = sum(self._general.values(), ZERO), sum(self._cout.values(), ZERO)
        self.volume_general = _decimal(volume, MILLIONIEME)
        self.cout_total = _decimal(cout, MILLIONIEME)
        self.jours_sans_facture = _plages(j for j in _jours(debut, fin) if j not in self._general)

        self.prix_fixe = False
        if volume > 0:
            self._prix = cout / volume
        elif cle.prix_unitaire:
            self._prix, self.prix_fixe = Fraction(cle.prix_unitaire), True
            self.alertes.append(
                f"Aucune facture d'eau avec ses m³ sur la période : prix fixe de la clé utilisé "
                f"({cle.prix_unitaire} €/m³).")
        else:
            self._prix = None
            self.alertes.append("Aucune facture d'eau avec ses m³ sur la période : prix du m³ inconnu.")
        # Prix public (28 chiffres) ; les montants, eux, partent toujours de la fraction exacte
        self.prix = (Decimal(self._prix.numerator) / Decimal(self._prix.denominator)
                     if self._prix is not None else None)
        if self.jours_sans_facture and self.factures:
            texte = ", ".join(f"du {a:%d/%m/%Y} au {b:%d/%m/%Y}" for a, b in self.jours_sans_facture)
            self.alertes.append(
                f"Pas de facture d'eau {texte} : les locaux à compteur y sont comptés au prix moyen, "
                "mais le reste du compteur général n'y est pas connu (attendre la facture).")

        # 2. Sous-compteurs : consommation par jour de chaque local relevé
        self._par_local = {}  # local -> {jour: m³}
        self.estimes = {}     # local -> nombre de jours estimés
        releves = defaultdict(list)
        for releve in (Consommation.objects.filter(cle_repartition=cle).select_related('local')
                       .order_by('date_releve', 'pk')):
            releves[releve.local].append(releve)
        for local, liste in releves.items():
            intervalles, sans_debut = _intervalles(liste)
            if sans_debut:
                self.alertes.append(
                    f"Porte {local.numero_porte} : le premier relevé (du {sans_debut[0].date_releve:%d/%m/%Y}) "
                    "n'a pas de date de début ; sa consommation ne peut pas être étalée et n'est pas comptée.")
            if not intervalles:
                continue
            jours, estimes = {}, 0
            premier, dernier = intervalles[0], intervalles[-1]
            for jour in _jours(debut, fin):
                taux = next((t for a, b, t in intervalles if a <= jour <= b), None)
                if taux is None:
                    if jour < premier[0]:
                        taux = premier[2]
                    elif jour > dernier[1]:
                        taux = dernier[2]
                    else:
                        taux = ZERO  # entre deux relevés sans lien (compteur changé)
                    if jour < premier[0] or jour > dernier[1]:
                        estimes += 1
                jours[jour] = taux
            self._par_local[local] = jours
            self.estimes[local] = estimes
            if estimes:
                if dernier[1] < fin:
                    self.alertes.append(
                        f"Porte {local.numero_porte} : dernier relevé le {dernier[1]:%d/%m/%Y}, consommation "
                        f"estimée ensuite (au rythme du dernier relevé). Faire un relevé.")
                if premier[0] > debut:
                    self.alertes.append(
                        f"Porte {local.numero_porte} : pas de relevé avant le {premier[0]:%d/%m/%Y}, "
                        "consommation estimée avant cette date.")

        # 3. Reste = compteur général - sous-compteurs, jours couverts par une facture
        self._reste = {jour: m3 - sum((j.get(jour, ZERO) for j in self._par_local.values()), ZERO)
                       for jour, m3 in self._general.items()}
        total_reste = sum(self._reste.values(), ZERO)
        if total_reste < 0:
            self.alertes.append(
                f"Les sous-compteurs dépassent le compteur général de {_decimal(-total_reste)} m³ : "
                "vérifier les relevés, ou une facture estimée par le fournisseur.")
        elif total_reste > 0 and not cle.local_du_reste_id:
            self.alertes.append(
                f"Reste du compteur général ({_decimal(total_reste)} m³) attribué à aucun local : "
                "choisir le « local qui paie le reste » dans la clé.")
        self._alerte_fuite()

    def _alerte_fuite(self):
        """Reste par jour nettement plus fort sur une facture que d'habitude : fuite possible."""
        moyennes = []
        for facture in self.factures:
            d = facture['depense']
            jours = [j for j in _jours(max(d.date_debut, self.debut), min(d.date_fin, self.fin))]
            if jours:
                moyennes.append((d, sum((self._reste.get(j, ZERO) for j in jours), ZERO) / len(jours)))
        if len(moyennes) < 3:
            return
        for depense, moyenne in moyennes:
            autres = sorted(m for d, m in moyennes if d != depense)
            mediane = autres[len(autres) // 2]
            if mediane > 0 and moyenne > 2 * mediane:
                self.alertes.append(
                    f"Reste du compteur général inhabituel du {depense.date_debut:%d/%m/%Y} au "
                    f"{depense.date_fin:%d/%m/%Y} ({_decimal(moyenne)} m³/jour, deux fois plus que "
                    "d'habitude) : à vérifier (fuite, facture estimée ou simple hausse saisonnière).")

    # ------------------------------------------------------------------ calcul exact (interne)

    def _m3_local(self, local, du=None, au=None):
        jours = self._par_local.get(local)
        if jours is None:
            return None
        du, au = du or self.debut, au or self.fin
        return sum((m3 for jour, m3 in jours.items() if du <= jour <= au), ZERO)

    def _m3_reste(self, du=None, au=None):
        du, au = du or self.debut, au or self.fin
        return max(sum((m3 for jour, m3 in self._reste.items() if du <= jour <= au), ZERO), ZERO)

    def _euros(self, m3):
        return _decimal(m3 * self._prix) if (m3 is not None and self._prix is not None) else None

    # ------------------------------------------------------------------ lecture

    def m3_local(self, local, du=None, au=None):
        """m³ relevés (ou estimés) d'un local entre du et au (bornes comprises)."""
        m3 = self._m3_local(local, du, au)
        return _decimal(m3, MILLIONIEME) if m3 is not None else None

    def m3_reste(self, du=None, au=None):
        """Reste du compteur général entre du et au (jamais négatif)."""
        return _decimal(self._m3_reste(du, au), MILLIONIEME)

    def montant_local(self, local, du=None, au=None):
        """Montant dû pour le compteur d'un local entre du et au (None sans relevé ou sans prix)."""
        return self._euros(self._m3_local(local, du, au))

    def montant_reste(self, du=None, au=None):
        return self._euros(self._m3_reste(du, au))

    def prix_affiche(self):
        return _decimal(self._prix, Decimal('0.0001')) if self._prix is not None else None

    def repartition(self):
        """Une ligne par local relevé, plus le reste : m³ et montant sur toute la période."""
        lignes = []
        for local in sorted(self._par_local, key=lambda l: (l.etage, l.numero_porte)):
            lignes.append({'local': local, 'm3': _decimal(self._m3_local(local)),
                           'montant': self.montant_local(local),
                           'jours_estimes': self.estimes.get(local, 0), 'reste': False})
        m3 = self._m3_reste()
        if m3 > 0 or self.cle.local_du_reste_id:
            lignes.append({'local': self.cle.local_du_reste, 'm3': _decimal(m3), 'montant': self._euros(m3),
                           'jours_estimes': 0, 'reste': True})
        return lignes

    def part_du_local(self, local, du=None, au=None):
        """Lignes (libellé, m³, montant) dues pour un local entre du et au."""
        du, au = du or self.debut, au or self.fin
        lignes = []
        m3 = self._m3_local(local, du, au)
        if m3 is not None:
            lignes.append((f"{self.cle.nom} - compteur de la porte {local.numero_porte}", _decimal(m3),
                           self._euros(m3)))
        if self.cle.local_du_reste_id == local.pk:
            m3 = self._m3_reste(du, au)
            lignes.append((f"{self.cle.nom} - reste du compteur général (non relevé)",
                           _decimal(m3), self._euros(m3)))
        return lignes
