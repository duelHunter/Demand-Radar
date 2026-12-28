"""Validators, registered by name. Add one here and it runs in the validate stage."""

from .base import Research, Validator
from .wtp import WtpValidator

VALIDATORS: dict[str, Validator] = {v.name: v for v in (WtpValidator(),)}

__all__ = ["VALIDATORS", "Research", "Validator"]
