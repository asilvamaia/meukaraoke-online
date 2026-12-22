"""Flask blueprints for Meu Karaoke Online."""

from pikaraoke.routes.platform_admin import bp as platform_admin_bp
from pikaraoke.routes.public import bp as public_bp
from pikaraoke.routes.room_api import bp as room_api_bp
from pikaraoke.routes.rooms import bp as rooms_bp

ALL_BLUEPRINTS = [
    public_bp,
    rooms_bp,
    room_api_bp,
    platform_admin_bp,
]
