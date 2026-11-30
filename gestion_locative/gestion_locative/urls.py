from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.urls import path, include, re_path
from django.views.generic import RedirectView
from django.views.static import serve

from core import mcp, oauth

urlpatterns = [
    path('', RedirectView.as_view(url='/app/', permanent=False)),

    # Connecteur Claude (MCP) et sa connexion OAuth : voir docs/MCP.md
    path('mcp', mcp.point_mcp, name='mcp'),
    path('mcp/', mcp.point_mcp),
    path('.well-known/oauth-protected-resource', oauth.metadonnees_ressource),
    path('.well-known/oauth-protected-resource/mcp', oauth.metadonnees_ressource),
    path('.well-known/oauth-authorization-server', oauth.metadonnees_serveur),
    path('oauth/enregistrer/', oauth.enregistrer, name='oauth_enregistrer'),
    path('oauth/autoriser/', oauth.autoriser, name='oauth_autoriser'),
    path('oauth/jeton/', oauth.jeton, name='oauth_jeton'),

    path('api/', include('core.urls')),
    path('app/', include('core.urls_app')),
    # Les justificatifs fiscaux sont des documents prives : ils ne sont servis
    # qu'a un utilisateur connecte, jamais en acces anonyme.
    re_path(
        r'^media/(?P<path>.*)$',
        login_required(serve),
        {'document_root': settings.MEDIA_ROOT},
        name='media',
    ),
]
