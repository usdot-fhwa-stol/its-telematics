"""Metric modules: one folder per metric. Every folder here is imported, which registers its
MetricModule subclass under its `name`; V2X_METRICS_MODULES picks the ones that run (`all`: every one)."""

import importlib
import pkgutil

from ..framework import MetricModule

for _m in pkgutil.iter_modules(__path__):
    importlib.import_module(f"{__name__}.{_m.name}")


def get(names: list[str]) -> list[type[MetricModule]]:
    if names == ["all"]:
        names = sorted(MetricModule.registry)
    if unknown := [n for n in names if n not in MetricModule.registry]:
        raise ValueError(f"unknown V2X_METRICS_MODULES {unknown}; available: {sorted(MetricModule.registry)}")
    return [MetricModule.registry[n] for n in names]
