from django.urls import path
from core import views_app

urlpatterns = [
    # Auth
    path('login/', views_app.login_view, name='app_login'),
    path('logout/', views_app.logout_view, name='app_logout'),
    path('compte/mot-de-passe/', views_app.MotDePasseView.as_view(), name='app_mot_de_passe'),

    # Dashboard
    path('', views_app.dashboard_view, name='app_dashboard'),

    # Depenses
    path('depenses/ajouter/', views_app.depense_quick_add_view, name='app_depense_quick_add'),

    # Factures envoyées depuis le téléphone (classées ensuite par Claude)
    path('factures/', views_app.factures_view, name='app_factures'),
    path('factures/<int:pk>/miniature/', views_app.piece_miniature_view, name='app_piece_miniature'),
    path('point-comptable/<str:jeton>/', views_app.point_comptable_zip_view, name='app_point_comptable_zip'),

    # Immeubles - detail + tabs
    path('immeubles/<int:pk>/', views_app.immeuble_detail_view, name='app_immeuble_detail'),
    path('immeubles/<int:pk>/tab/<str:tab>/', views_app.immeuble_tab_view, name='app_immeuble_tab'),

    # Immeubles - CRUD
    path('immeubles/creer/', views_app.immeuble_create_view, name='app_immeuble_create'),
    path('immeubles/<int:pk>/modifier/', views_app.immeuble_edit_view, name='app_immeuble_edit'),
    path('immeubles/<int:pk>/supprimer/', views_app.immeuble_delete_view, name='app_immeuble_delete'),

    # Locaux - CRUD
    path('immeubles/<int:immeuble_pk>/locaux/creer/', views_app.local_create_view, name='app_local_create'),
    path('locaux/<int:pk>/modifier/', views_app.local_edit_view, name='app_local_edit'),
    path('locaux/<int:pk>/supprimer/', views_app.local_delete_view, name='app_local_delete'),

    # Baux - detail + tabs
    path('baux/<int:pk>/', views_app.bail_detail_view, name='app_bail_detail'),
    path('baux/<int:pk>/tab/<str:tab>/', views_app.bail_tab_view, name='app_bail_tab'),

    # Baux - CRUD
    path('locaux/<int:local_pk>/baux/creer/', views_app.bail_create_view, name='app_bail_create'),
    path('baux/<int:pk>/modifier/', views_app.bail_edit_view, name='app_bail_edit'),
    path('baux/<int:pk>/supprimer/', views_app.bail_delete_view, name='app_bail_delete'),

    # Tarifications - CRUD
    path('baux/<int:bail_pk>/tarifications/creer/', views_app.tarification_create_view, name='app_tarification_create'),
    path('tarifications/<int:pk>/modifier/', views_app.tarification_edit_view, name='app_tarification_edit'),
    path('tarifications/<int:pk>/supprimer/', views_app.tarification_delete_view, name='app_tarification_delete'),

    # Occupants - CRUD
    path('baux/<int:bail_pk>/occupants/creer/', views_app.occupant_create_view, name='app_occupant_create'),
    path('occupants/<int:pk>/modifier/', views_app.occupant_edit_view, name='app_occupant_edit'),
    path('occupants/<int:pk>/supprimer/', views_app.occupant_delete_view, name='app_occupant_delete'),

    # Estimations - CRUD
    path('immeubles/<int:immeuble_pk>/estimations/creer/', views_app.estimation_create_view, name='app_estimation_create'),
    path('estimations/<int:pk>/modifier/', views_app.estimation_edit_view, name='app_estimation_edit'),
    path('estimations/<int:pk>/supprimer/', views_app.estimation_delete_view, name='app_estimation_delete'),

    # Credits - CRUD
    path('immeubles/<int:immeuble_pk>/credits/creer/', views_app.credit_create_view, name='app_credit_create'),
    path('credits/<int:pk>/', views_app.credit_detail_view, name='app_credit_detail'),
    path('credits/<int:pk>/modifier/', views_app.credit_edit_view, name='app_credit_edit'),
    path('credits/<int:pk>/echeances/payer-passees/', views_app.credit_payer_echeances_passees_view, name='app_credit_payer_passees'),
    path('echeances/<int:pk>/basculer/', views_app.echeance_basculer_view, name='app_echeance_basculer'),
    path('credits/<int:pk>/supprimer/', views_app.credit_delete_view, name='app_credit_delete'),
    path('credits/<int:credit_pk>/recalages/creer/', views_app.recalage_create_view, name='app_recalage_create'),
    path('recalages/<int:pk>/modifier/', views_app.recalage_edit_view, name='app_recalage_edit'),
    path('recalages/<int:pk>/supprimer/', views_app.recalage_delete_view, name='app_recalage_delete'),
    path('credits/<int:credit_pk>/interets-reels/creer/', views_app.interets_reels_create_view,
         name='app_interets_reels_create'),
    path('interets-reels/<int:pk>/modifier/', views_app.interets_reels_edit_view, name='app_interets_reels_edit'),
    path('interets-reels/<int:pk>/supprimer/', views_app.interets_reels_delete_view,
         name='app_interets_reels_delete'),

    # Depenses - CRUD
    path('immeubles/<int:immeuble_pk>/depenses/creer/', views_app.depense_create_view, name='app_depense_create'),
    path('depenses/<int:pk>/modifier/', views_app.depense_edit_view, name='app_depense_edit'),
    path('depenses/<int:pk>/supprimer/', views_app.depense_delete_view, name='app_depense_delete'),

    # Cles de repartition - CRUD + detail
    path('immeubles/<int:immeuble_pk>/cles/creer/', views_app.cle_create_view, name='app_cle_create'),
    path('cles/<int:pk>/', views_app.cle_detail_view, name='app_cle_detail'),
    path('cles/<int:pk>/modifier/', views_app.cle_edit_view, name='app_cle_edit'),
    path('cles/<int:pk>/supprimer/', views_app.cle_delete_view, name='app_cle_delete'),

    # Quotes-parts - CRUD
    path('cles/<int:cle_pk>/quotesparts/creer/', views_app.quotepart_create_view, name='app_quotepart_create'),
    path('quotesparts/<int:pk>/modifier/', views_app.quotepart_edit_view, name='app_quotepart_edit'),
    path('quotesparts/<int:pk>/supprimer/', views_app.quotepart_delete_view, name='app_quotepart_delete'),

    # Consommations - CRUD
    path('immeubles/<int:immeuble_pk>/consommations/creer/', views_app.consommation_create_view, name='app_consommation_create'),
    path('consommations/<int:pk>/modifier/', views_app.consommation_edit_view, name='app_consommation_edit'),
    path('consommations/<int:pk>/supprimer/', views_app.consommation_delete_view, name='app_consommation_delete'),

    # Regularisations - CRUD
    path('baux/<int:bail_pk>/regularisations/creer/', views_app.regularisation_create_view, name='app_regularisation_create'),
    path('regularisations/<int:pk>/modifier/', views_app.regularisation_edit_view, name='app_regularisation_edit'),
    path('regularisations/<int:pk>/supprimer/', views_app.regularisation_delete_view, name='app_regularisation_delete'),

    # Ajustements - CRUD
    path('baux/<int:bail_pk>/ajustements/creer/', views_app.ajustement_create_view, name='app_ajustement_create'),
    path('ajustements/<int:pk>/modifier/', views_app.ajustement_edit_view, name='app_ajustement_edit'),
    path('ajustements/<int:pk>/supprimer/', views_app.ajustement_delete_view, name='app_ajustement_delete'),

    # Proprietaires
    path('proprietaires/', views_app.proprietaires_view, name='app_proprietaires'),
    path('proprietaires/creer/', views_app.proprietaire_create_view, name='app_proprietaire_create'),
    path('proprietaires/<int:pk>/modifier/', views_app.proprietaire_edit_view, name='app_proprietaire_edit'),
    path('proprietaires/<int:pk>/supprimer/', views_app.proprietaire_delete_view, name='app_proprietaire_delete'),

    # Charges fiscales (deductibles, avec justificatif)
    path('immeubles/<int:immeuble_pk>/copropriete/creer/', views_app.releve_copro_create_view, name='app_releve_copro_create'),
    path('copropriete/<int:pk>/modifier/', views_app.releve_copro_edit_view, name='app_releve_copro_edit'),
    path('copropriete/<int:pk>/supprimer/', views_app.releve_copro_delete_view, name='app_releve_copro_delete'),
    path('immeubles/<int:immeuble_pk>/charges-fiscales/creer/', views_app.charge_fiscale_create_view, name='app_charge_fiscale_create'),
    path('charges-fiscales/<int:pk>/modifier/', views_app.charge_fiscale_edit_view, name='app_charge_fiscale_edit'),
    path('charges-fiscales/<int:pk>/supprimer/', views_app.charge_fiscale_delete_view, name='app_charge_fiscale_delete'),

    # Amortissements (LMNP)
    path('immeubles/<int:immeuble_pk>/amortissements/creer/', views_app.amortissement_create_view, name='app_amortissement_create'),
    path('amortissements/<int:pk>/modifier/', views_app.amortissement_edit_view, name='app_amortissement_edit'),
    path('amortissements/<int:pk>/supprimer/', views_app.amortissement_delete_view, name='app_amortissement_delete'),

    # Vacances locatives
    path('immeubles/<int:immeuble_pk>/vacances/creer/', views_app.vacance_create_view, name='app_vacance_create'),
    path('vacances/<int:pk>/modifier/', views_app.vacance_edit_view, name='app_vacance_edit'),
    path('vacances/<int:pk>/supprimer/', views_app.vacance_delete_view, name='app_vacance_delete'),

    # Quittances du mois d'un immeuble (ZIP)
    path('immeubles/<int:pk>/quittances-zip/', views_app.quittances_zip_view, name='app_quittances_zip'),

    # Connecteur Claude : documents preparés, archives du NAS, réglages
    path('documents/<str:jeton>/', views_app.document_lien_view, name='app_document_lien'),
    path('documents-generes/<int:pk>/', views_app.document_genere_fichier_view, name='app_document_genere'),
    path('documents-generes/<int:pk>/regenerer/', views_app.document_genere_regenerer_view,
         name='app_document_genere_regenerer'),
    path('documents-generes/<int:pk>/supprimer/', views_app.document_genere_supprimer_view,
         name='app_document_genere_supprimer'),
    path('archives/fichier/', views_app.archives_fichier_view, name='app_archives_fichier'),
    path('reglages/', views_app.reglages_view, name='app_reglages'),
    path('sauvegardes/<str:nom>/', views_app.sauvegarde_fichier_view, name='app_sauvegarde_fichier'),

    # Patrimoine
    path('patrimoine/', views_app.patrimoine_dashboard_view, name='app_patrimoine'),
    path('immeubles/<int:pk>/fiscal/', views_app.bilan_fiscal_view, name='app_bilan_fiscal'),
]
