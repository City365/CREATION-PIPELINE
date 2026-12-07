"""Transitional alias to app.persistence.workspace_catalog."""

import sys

from app.persistence import workspace_catalog as _catalog

sys.modules[__name__] = _catalog
