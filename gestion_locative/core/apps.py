from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        # Branche la mise à jour automatique des fiches d'un relevé de copropriété (signaux).
        from . import copropriete  # noqa: F401
