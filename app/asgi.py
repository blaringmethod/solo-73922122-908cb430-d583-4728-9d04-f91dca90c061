"""ASGI entrypoint used by uvicorn/gunicorn (kept side-effect free for tests:

``app.main`` only defines the factory; importing it never touches the disk).
"""

import os

from .main import create_app

app = create_app(os.environ.get("DATA_DIR", "./data"))
