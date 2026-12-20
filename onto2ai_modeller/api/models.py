"""Backward compatibility for the v1.1 Modeller spelling."""
import sys

from onto2ai_modeler.api import models

sys.modules[__name__] = models
