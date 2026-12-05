"""material.py — the mechanical card of the contract's material (registry lookup, permissible strain).

WHAT: `resolve(name, start)` returns the in-plane modulus, Poisson ratio and the permissible-strain inputs of a
  material of `3d materials list` (builtin < user < project `materials.yaml`, the project layer searched from `start`);
  `permissible_strain` applies `structural.hooks.permissible_strain` for a bending fibre IN the layer plane (the 2D
  backend only runs when the print axis is the tube axis, so the fibre is perpendicular to the build axis).
WHY: one source of material numbers for every `3d` structural command; a typo in `material:` is an `InvalidArgument`
  naming the YAML path and the accepted materials.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from functional import fields as f


@dataclass(frozen=True)
class Card:
    name: str
    e_mpa: float
    poisson: float
    strain_limit_pct: float
    layer_adhesion: float
    defaulted: tuple[str, ...]


def resolve(name: str, start: Path) -> Card:
    from registries.materials import load_materials

    materials = load_materials(start=start)
    if name not in materials:
        raise f.bad(
            "material",
            name,
            sorted(materials),
            "Run `3d materials list` to see the materials.",
        )
    m = materials[name]
    return Card(
        name,
        m.e_modulus_mpa,
        m.poisson,
        m.strain_limit_pct,
        m.layer_adhesion,
        tuple(m.defaulted),
    )


def permissible_strain(card: Card, *, repeated_use: bool) -> float:
    """Dimensionless permissible strain of an in-plane bending fibre (cos to the build axis = 0)."""
    from structural.hooks import permissible_strain as table

    return float(
        table(
            card.strain_limit_pct, card.layer_adhesion, 0.0, repeated_use=repeated_use
        )
    )
