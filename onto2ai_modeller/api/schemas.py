"""Backward compatibility for the v1.1 Modeller spelling."""
import sys

from onto2ai_modeler.api import schemas

sys.modules[__name__] = schemas
