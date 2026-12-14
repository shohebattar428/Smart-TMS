from .services import get_website_settings


def website_context(request):
    """Provide configurable public site settings across public & auth templates."""
    return {
        'site_settings': get_website_settings(),
    }
